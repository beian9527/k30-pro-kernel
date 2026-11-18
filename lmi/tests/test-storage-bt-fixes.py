#!/usr/bin/env python3
"""Exercise UFS, ICE, and Bluetooth driver functions with host-side faults."""

import importlib
import os
from pathlib import Path
import re
import tempfile
import unittest


run_command = importlib.import_module("test-rest-fixes").run_command
ROOT = Path(__file__).resolve().parents[2]


def read_source(path):
    revision = os.environ.get("LMI_TEST_REVISION")
    if revision:
        return run_command(
            ["git", "show", f"{revision}:{path}"], cwd=ROOT, check=True,
            capture_output=True, text=True,
        ).stdout
    return (ROOT / path).read_text()


def function(source, name):
    match = re.search(r"^[\w ]+\b" + name + r"\([^;]*?\)\n\{", source, re.M)
    opening = match.end() - 1
    depth = 1
    end = opening + 1
    while depth:
        depth += (source[end] == "{") - (source[end] == "}")
        end += 1
    return source[match.start():end]


class DriverFaults(unittest.TestCase):
    def run_fixture(self, stubs, functions, main):
        with tempfile.TemporaryDirectory(prefix="lmi-storage-bt-") as tmp:
            path = Path(tmp) / "test.c"
            binary = path.with_suffix("")
            path.write_text(stubs + "\n" + "\n\n".join(functions) + "\n" + main)
            build = run_command(
                ["cc", "-std=gnu11", "-Wall", "-Werror",
                 "-Wno-unused-function", str(path), "-o", str(binary)],
                capture_output=True, text=True,
            )
            self.assertEqual(build.returncode, 0, build.stderr)
            result = run_command([str(binary)], capture_output=True, text=True, cwd=tmp)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_d01_ufs_supply(self):
        platform = read_source("drivers/ufs/host/ufshcd-pltfrm.c")
        core = read_source("drivers/ufs/core/ufshcd.c")
        helpers = []
        if "static bool phandle_exists(" in platform:
            helpers.append(function(platform, "phandle_exists"))
        self.run_fixture(UFS_SUPPLY_STUBS, [
            *helpers, function(platform, "ufshcd_populate_vreg"),
            function(core, "ufshcd_get_vreg"),
        ], UFS_SUPPLY_TEST)

    def test_d10_ice_resume(self):
        ice = read_source("drivers/soc/qcom/ice.c")
        self.run_fixture(ICE_RESUME_STUBS, [
            function(ice, "qcom_ice_suspend"), function(ice, "qcom_ice_resume"),
        ], ICE_RESUME_TEST)


UFS_SUPPLY_STUBS = r'''
#include <assert.h>
#include <errno.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define EPROBE_DEFER 517
#define MAX_PROP_SIZE 32
#define GFP_KERNEL 0
#define IS_ERR(ptr) ((intptr_t)(ptr) < 0)
#define PTR_ERR(ptr) ((int)(intptr_t)(ptr))
typedef uint32_t __be32;

struct property { int length; };
struct device_node { bool present, resolves; struct property prop; };
struct regulator { int unused; };
struct device { struct device_node *of_node; struct regulator *provider; };
struct ufs_vreg { const char *name; unsigned int max_uA; struct regulator *reg; };
static struct ufs_vreg supply;
static int diagnostics, gets, node_refs, allocs;

static const struct property *of_find_property(const struct device_node *node,
                                               const char *name, int *length)
{
    if (!node->present)
        return NULL;
    if (length)
        *length = node->prop.length;
    return &node->prop;
}

static struct device_node *of_parse_phandle(const struct device_node *node,
                                           const char *name, int index)
{
    assert(index == 0);
    if (!node->resolves)
        return NULL;
    node_refs++;
    return (struct device_node *)node;
}

static void of_node_put(struct device_node *node)
{
    assert(node);
    assert(--node_refs == 0);
}

static void *devm_kzalloc(struct device *dev, size_t size, int flags)
{
    assert(size == sizeof(supply));
    allocs++;
    return &supply;
}

static const char *devm_kstrdup(struct device *dev, const char *name, int flags)
{
    return name;
}

static int of_property_read_u32(struct device_node *node, const char *name,
                               unsigned int *value)
{
    *value = 120000;
    return 0;
}

static struct regulator *devm_regulator_get(struct device *dev, const char *name)
{
    gets++;
    return dev->provider ? dev->provider : (void *)(intptr_t)-EPROBE_DEFER;
}

#define dev_dbg(...) do {} while (0)
#define dev_info(...) do {} while (0)
#define dev_err(...) (diagnostics++)
'''

UFS_SUPPLY_TEST = r'''
int main(void)
{
    struct device_node node = { .prop.length = sizeof(__be32) };
    struct regulator provider;
    struct device dev = { .of_node = &node };
    struct ufs_vreg *vreg = NULL;

    assert(ufshcd_populate_vreg(&dev, "vdd-hba", &vreg, true) == 0);
    assert(!vreg && !allocs && !diagnostics);

    node.present = true;
    assert(ufshcd_populate_vreg(&dev, "vcc", &vreg, false) == -EINVAL);
    assert(!vreg && !allocs && diagnostics == 1);

    node.resolves = true;
    node.prop.length = 2 * sizeof(__be32);
    assert(ufshcd_populate_vreg(&dev, "vccq", &vreg, false) == -EINVAL);
    assert(!vreg && !allocs && diagnostics == 2);

    node.prop.length = sizeof(__be32);
    assert(ufshcd_populate_vreg(&dev, "vccq2", &vreg, false) == 0);
    assert(vreg && allocs == 1 && !node_refs);
    assert(vreg->max_uA == 120000);
    assert(ufshcd_get_vreg(&dev, vreg) == -EPROBE_DEFER);
    assert(gets == 1);

    dev.provider = &provider;
    assert(ufshcd_get_vreg(&dev, vreg) == 0);
    assert(vreg->reg == &provider && gets == 2);
    return 0;
}
'''


ICE_RESUME_STUBS = r'''
#include <assert.h>
#include <stdbool.h>
#include <errno.h>
#include <string.h>

struct clk { int count, error; char id; };
struct qcom_ice {
    void *dev;
    struct clk *core_clk, *iface_clk;
    bool hwkm_init_complete;
};
static int bist_error, bist_checks, hwkm_inits, disabled_count;
static char disabled[8];

static int clk_prepare_enable(struct clk *clk)
{
    if (clk->error)
        return clk->error;
    clk->count++;
    return 0;
}

static void clk_disable_unprepare(struct clk *clk)
{
    assert(clk->count > 0);
    clk->count--;
    disabled[disabled_count++] = clk->id;
}

static void qcom_ice_hwkm_init(struct qcom_ice *ice)
{
    assert(ice->core_clk->count == 1 && ice->iface_clk->count == 1);
    assert(!ice->hwkm_init_complete);
    ice->hwkm_init_complete = true;
    hwkm_inits++;
}

static int qcom_ice_wait_bist_status(struct qcom_ice *ice)
{
    assert(ice->hwkm_init_complete);
    assert(ice->core_clk->count == 1 && ice->iface_clk->count == 1);
    bist_checks++;
    return bist_error;
}

static void dev_err(void *dev, const char *fmt, ...)
{
}
'''

ICE_RESUME_TEST = r'''
int main(void)
{
    struct clk core = { .id = 'c', .error = -EIO };
    struct clk iface = { .id = 'i' };
    struct qcom_ice ice = { .core_clk = &core, .iface_clk = &iface };

    assert(qcom_ice_resume(&ice) == -EIO);
    assert(!core.count && !iface.count && !hwkm_inits && !disabled_count);

    core.error = 0;
    iface.error = -EIO;
    assert(qcom_ice_resume(&ice) == -EIO);
    assert(!core.count && !iface.count && !hwkm_inits);
    assert(disabled_count == 1 && disabled[0] == 'c');

    iface.error = 0;
    bist_error = -ETIMEDOUT;
    for (int i = 0; i < 2; i++) {
        assert(qcom_ice_resume(&ice) == -ETIMEDOUT);
        assert(!core.count && !iface.count && !ice.hwkm_init_complete);
    }
    assert(disabled_count == 5 && !memcmp(disabled, "cicic", 5));
    assert(bist_checks == 2 && hwkm_inits == 2);

    bist_error = 0;
    assert(qcom_ice_resume(&ice) == 0);
    assert(core.count == 1 && iface.count == 1 && ice.hwkm_init_complete);
    assert(qcom_ice_suspend(&ice) == 0);
    assert(!core.count && !iface.count && !ice.hwkm_init_complete);
    return 0;
}
'''


if __name__ == "__main__":
    unittest.main()
