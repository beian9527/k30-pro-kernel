#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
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
    match = re.search(r"^[\w *]+\b" + name + r"\([^;]*?\)\n\{", source, re.M)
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

    def test_d12_ufs_hce(self):
        core = read_source("drivers/ufs/core/ufshcd.c")
        qcom = read_source("drivers/ufs/host/ufs-qcom.c")
        self.run_fixture(UFS_HCE_STUBS, [
            function(qcom, "ufs_qcom_ice_enable"),
            function(qcom, "ufs_qcom_hce_enable_notify"),
            function(qcom, "ufs_qcom_fw_managed_hce_enable_notify"),
            UFS_HCE_NOTIFY,
            function(core, "ufshcd_hba_execute_hce"),
            function(core, "ufshcd_hba_enable"),
        ], UFS_HCE_TEST)

    def test_d11_qca_power_off(self):
        qca = read_source("drivers/bluetooth/hci_qca.c")
        self.run_fixture(QCA_POWER_STUBS, [
            function(qca, "qca_power_off"), function(qca, "qca_hci_shutdown"),
        ], QCA_POWER_TEST)

    def test_d09_qca_firmware(self):
        btqca = read_source("drivers/bluetooth/btqca.c")
        setup = function(btqca, "qca_uart_setup")
        call = "ret = qca_uart_setup(&hdev, 0, QCA_QCA6390, ver, NULL, NULL"
        if "bool *rom_fallback" in setup:
            call += ", &rom);"
        else:
            call += "); rom = ret == -ENOENT || ret == -EAGAIN;"
        self.run_fixture(QCA_FW_STUBS, [
            function(btqca, "qca_download_firmware"), setup,
        ], QCA_FW_TEST.replace("CALL_SETUP", call))

    def test_d04_qca_wake_ack(self):
        qca = read_source("drivers/bluetooth/hci_qca.c")
        self.run_fixture(QCA_IBS_STUBS, [
            function(qca, "send_hci_ibs_cmd"), function(qca, "device_woke_up"),
        ], QCA_IBS_TEST)

    def test_d08_qca_baudrate_tx(self):
        serdev = read_source("drivers/bluetooth/hci_serdev.c")
        qca = read_source("drivers/bluetooth/hci_qca.c")
        tx_done = function(qca, "qca_tx_done") if "static void qca_tx_done(" in qca else ""
        self.run_fixture(QCA_TX_STUBS, [
            function(serdev, "hci_uart_tx_complete"),
            function(serdev, "hci_uart_dequeue"),
            function(serdev, "hci_uart_write_work"),
            function(serdev, "hci_uart_flush"),
            tx_done, function(qca, "qca_set_baudrate"),
        ], QCA_TX_TEST.replace("TX_DONE", "qca_tx_done" if tx_done else "NULL"))

    def test_d08_geni_tx_empty(self):
        geni = read_source("drivers/tty/serial/qcom_geni_serial.c")
        self.run_fixture(GENI_TX_STUBS, [
            function(geni, "qcom_geni_serial_main_active"),
            function(geni, "qcom_geni_serial_tx_empty"),
        ], GENI_TX_TEST)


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


UFS_HCE_STUBS = r'''
#include <assert.h>
#include <stdbool.h>
#include <errno.h>

#define UFSHCD_CAP_CRYPTO 1
#define UFSHCI_QUIRK_BROKEN_HCE 1
#define UFSHCD_UIC_MASK 1
#define CONTROLLER_ENABLE 1
#define REG_CONTROLLER_ENABLE 0
#define dev_err(...) do {} while (0)

enum ufs_notify_change_status { PRE_CHANGE, POST_CHANGE };
struct ufs_hba;
struct ufs_qcom_host { struct ufs_hba *hba; void *ice; };
struct ufs_params { int hba_enable_delay_us; };
struct ufs_hba {
    int caps, quirks;
    struct ufs_qcom_host *host;
    struct ufs_params *vps;
    bool active, irq, off, fw_managed;
};
static int pre_error, bist_error, hibern8_error, dme_error;
static int starts, stops, resets, bist_calls, allocator_calls;

static struct ufs_qcom_host *ufshcd_get_variant(struct ufs_hba *h)
{
    return h->host;
}

static int qcom_ice_enable(void *ice) { bist_calls++; return bist_error; }
static int ufs_qcom_power_up_sequence(struct ufs_hba *h) { return pre_error; }
static int ufs_qcom_enable_lane_clks(struct ufs_qcom_host *host) { return 0; }
static int ufs_qcom_check_hibern8(struct ufs_hba *h) { return hibern8_error; }
static void ufs_qcom_enable_hw_clk_gating(struct ufs_hba *h) { assert(h->irq); }
static void ufs_qcom_config_ice_allocator(struct ufs_qcom_host *host)
{
    allocator_calls++;
}

static void ufs_qcom_select_unipro_mode(struct ufs_qcom_host *host) {}
static bool ufshcd_is_hba_active(struct ufs_hba *h) { return h->active; }
static void ufshcd_set_link_off(struct ufs_hba *h) { h->off = true; }
static void ufshcd_hba_stop(struct ufs_hba *h) { h->active = false; stops++; }
static void ufshcd_hba_start(struct ufs_hba *h) { h->active = true; starts++; }
static void ufshcd_delay_us(unsigned int delay, unsigned int max) {}
static int ufshcd_wait_for_register(struct ufs_hba *h, int reg, int mask,
                                    int val, int interval, int timeout)
{
    return h->active ? 0 : -ETIMEDOUT;
}

static void ufshcd_enable_intr(struct ufs_hba *h, int mask) { h->irq = true; }
static void ufshcd_disable_intr(struct ufs_hba *h, int mask) { h->irq = false; }
static int ufshcd_dme_reset(struct ufs_hba *h) { resets++; return dme_error; }
static int ufshcd_dme_enable(struct ufs_hba *h) { return 0; }
'''

UFS_HCE_NOTIFY = r'''
static int ufshcd_vops_hce_enable_notify(struct ufs_hba *h,
                                        enum ufs_notify_change_status status)
{
    if (status == PRE_CHANGE && pre_error)
        return pre_error;
    if (h->fw_managed)
        return ufs_qcom_fw_managed_hce_enable_notify(h, status);
    return ufs_qcom_hce_enable_notify(h, status);
}
'''

UFS_HCE_TEST = r'''
int main(void)
{
    struct ufs_params params = {};
    struct ufs_hba h = { .caps = UFSHCD_CAP_CRYPTO, .vps = &params };
    struct ufs_qcom_host host = { .hba = &h };
    h.host = &host;

    pre_error = -EIO;
    assert(ufshcd_hba_enable(&h) == -EIO);
    assert(!starts && !bist_calls && !h.irq && h.off);

    pre_error = 0;
    bist_error = -ETIMEDOUT;
    assert(ufshcd_hba_enable(&h) == -ETIMEDOUT);
    assert(starts == 1 && stops == 1 && !h.active && !h.irq);
    assert(bist_calls == 1 && !allocator_calls && h.caps == UFSHCD_CAP_CRYPTO);

    bist_error = 0;
    assert(ufshcd_hba_enable(&h) == 0);
    assert(h.active && h.irq && bist_calls == 2 && allocator_calls == 1);

    bist_error = -ETIMEDOUT;
    assert(ufshcd_hba_enable(&h) == -ETIMEDOUT);
    assert(starts == 3 && stops == 3 && !h.active && !h.irq);
    assert(bist_calls == 3 && allocator_calls == 1);

    h.quirks = UFSHCI_QUIRK_BROKEN_HCE;
    h.fw_managed = true;
    pre_error = -EIO;
    assert(ufshcd_hba_enable(&h) == -EIO);
    assert(!resets && !h.irq && bist_calls == 3);

    pre_error = 0;
    dme_error = -EIO;
    assert(ufshcd_hba_enable(&h) == -EIO);
    assert(resets == 1 && !h.irq && bist_calls == 3);

    dme_error = 0;
    assert(ufshcd_hba_enable(&h) == -ETIMEDOUT);
    assert(resets == 2 && !h.irq && bist_calls == 4 && stops == 3);

    bist_error = 0;
    assert(ufshcd_hba_enable(&h) == 0);
    assert(resets == 3 && h.irq && bist_calls == 5 && stops == 3);
    return 0;
}
'''


QCA_POWER_STUBS = r'''
#include <assert.h>
#include <stdbool.h>
#include <errno.h>
#include <stddef.h>
#include <stdio.h>

enum { QCA_IBS_DISABLED, QCA_BT_OFF, QCA_POWER_OFF_FAILED, QCA_FW_INCOMPLETE };
enum { HCI_QUIRK_NON_PERSISTENT_SETUP };
enum { HCI_UART_PROTO_READY };
enum { QCA_MEMDUMP_IDLE };
enum qca_btsoc_type {
    QCA_ROME, QCA_QCA6390, QCA_WCN3988, QCA_WCN3990, QCA_WCN3991,
    QCA_WCN3998, QCA_WCN6750, QCA_WCN6855,
};
struct hci_uart;
struct hci_dev {
    struct hci_uart *hu;
    void *hw_error, *reset;
};
struct qca_data {
    unsigned long flags;
    int hci_ibs_lock, wake_retrans_timer, tx_idle_timer, memdump_state, wake_ack_pending;
    bool rx_enabled;
};
struct pwrseq_desc { bool powered_on, bt_enable, wlan_vote, rails; int error; };
struct qca_power { struct pwrseq_desc *pwrseq; };
struct qca_serdev { struct qca_power *bt_power; void *bt_en, *sw_ctrl; int dev; };
struct hci_uart {
    struct qca_data *priv;
    struct hci_dev *hdev;
    struct qca_serdev *serdev;
    unsigned long flags;
};
static int disable_calls, flushes, shutdowns, diagnostics;

static int pwrseq_disable(struct pwrseq_desc *desc)
{
    if (!desc->powered_on)
        return 0;
    disable_calls++;
    if (desc->error && !desc->wlan_vote)
        return desc->error;
    desc->powered_on = false;
    desc->bt_enable = false;
    desc->rails = desc->wlan_vote;
    return 0;
}

#define dev_err(...) (diagnostics++)
#define bt_dev_err(...) (diagnostics++)
#define BT_DBG(...) do { if (0) printf(__VA_ARGS__); } while (0)
#define spin_lock_irqsave(lock, flags) ((flags) = 0)
#define spin_unlock_irqrestore(lock, flags) ((void)(flags))
#define timer_delete_sync(timer) ((void)(timer))
#define msleep(ms) ((void)(ms))
#define usleep_range(min, max) do {} while (0)

static void set_bit(int n, unsigned long *v) { *v |= 1UL << n; }
static void clear_bit(int n, unsigned long *v) { *v &= ~(1UL << n); }
static bool test_bit(int n, unsigned long *v) { return *v & (1UL << n); }
static bool hci_test_quirk(struct hci_dev *hdev, int quirk) { return true; }
static struct hci_uart *hci_get_drvdata(struct hci_dev *hdev) { return hdev->hu; }
static struct qca_serdev *serdev_device_get_drvdata(struct qca_serdev *s) { return s; }
static enum qca_btsoc_type qca_soc_type(struct hci_uart *hu) { return QCA_QCA6390; }
static void qca_set_rx(struct hci_uart *hu, bool enable) { hu->priv->rx_enabled = enable; }
static void qca_flush(struct hci_uart *hu) { flushes++; }
static void host_set_baudrate(struct hci_uart *hu, unsigned int speed) {}
static void qca_send_power_pulse(struct hci_uart *hu, bool on) {}
static void qca_regulator_disable(struct qca_serdev *qcadev) {}
static void gpiod_set_value_cansleep(void *gpio, int value) {}
static bool gpiod_get_value_cansleep(void *gpio) { return false; }
static void qca_send_pre_shutdown_cmd(struct hci_dev *hdev) { shutdowns++; }
'''

QCA_POWER_TEST = r'''
int main(void)
{
    struct pwrseq_desc desc = {
        .powered_on = true, .bt_enable = true, .rails = true, .error = -EIO,
    };
    struct qca_power power = { .pwrseq = &desc };
    struct qca_serdev serdev = { .bt_power = &power };
    struct qca_data qca = { .rx_enabled = true };
    struct hci_dev hdev;
    struct hci_uart hu = { .priv = &qca, .hdev = &hdev, .serdev = &serdev };
    hdev.hu = &hu;

    assert(qca_hci_shutdown(&hdev) == -EIO);
    assert(desc.powered_on && desc.bt_enable && desc.rails);
    assert(!test_bit(QCA_BT_OFF, &qca.flags));
    assert(test_bit(QCA_POWER_OFF_FAILED, &qca.flags));
    assert(!qca.rx_enabled && test_bit(QCA_IBS_DISABLED, &qca.flags));
    assert(disable_calls == 1 && diagnostics == 1 && flushes == 1 && shutdowns == 1);

    desc.wlan_vote = true;
    assert(qca_hci_shutdown(&hdev) == 0);
    assert(test_bit(QCA_BT_OFF, &qca.flags));
    assert(!test_bit(QCA_POWER_OFF_FAILED, &qca.flags));
    assert(!desc.powered_on && !desc.bt_enable && desc.rails);
    assert(disable_calls == 2 && diagnostics == 1 && shutdowns == 1);
    return 0;
}
'''


QCA_FW_STUBS = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

typedef uint8_t u8;
typedef uint16_t u16;
typedef uint32_t u32;
enum qca_btsoc_type {
    QCA_QCA2066, QCA_QCA6390, QCA_WCN3950, QCA_WCN3988, QCA_WCN3990,
    QCA_WCN3991, QCA_WCN3998, QCA_WCN6750, QCA_WCN6855, QCA_WCN7850,
};
enum { TLV_TYPE_PATCH, ELF_TYPE_PATCH, TLV_TYPE_NVM };
enum { QCA_SKIP_EVT_NONE, QCA_SKIP_EVT_VSE_CC, QCA_SKIP_EVT_VSE };
enum { QCA_WCN3950_SOC_ID_T, QCA_WCN3950_SOC_ID_S, QCA_WCN3991_SOC_ID };
#define MAX_SIZE_PER_TLV_SEGMENT 243
#define bt_dev_info(...) do {} while (0)
#define bt_dev_err(...) do {} while (0)
#define bt_dev_dbg(hdev, ...) do { if (0) printf(__VA_ARGS__); } while (0)
#define le32_to_cpu(v) (v)
#define min(a, b) ((a) < (b) ? (a) : (b))
#define vmalloc malloc
#define vfree free

struct hci_dev { int dev; };
struct qca_btsoc_version { u32 soc_id; u16 rom_ver; };
struct qca_fw_config { int type, dnld_type, dnld_mode, user_baud_rate; char fwname[64]; };
struct firmware { size_t size; const u8 *data; };
static int patch_error, nvm_error, transfer_error, resets, patch_sent, nvm_sent;
static const u8 patch = 1, nvm = 2;
static const struct firmware patch_fw = { 1, &patch }, nvm_fw = { 1, &nvm };

static int request_firmware(const struct firmware **out, const char *name, int *dev)
{
    bool is_patch = strstr(name, "btfw");
    *out = is_patch ? &patch_fw : &nvm_fw;
    return is_patch ? patch_error : nvm_error;
}
static void release_firmware(const struct firmware *fw) {}
static bool qca_get_alt_nvm_file(char *name, size_t size) { return false; }
static bool qca_filename_has_extension(const char *name) { return true; }
static int qca_tlv_check_data(struct hci_dev *h, struct qca_fw_config *c, u8 *data,
                              size_t size, enum qca_btsoc_type type) { return 0; }
static int qca_tlv_send_segment(struct hci_dev *h, int len, const u8 *segment,
                                int mode, enum qca_btsoc_type type)
{
    if (*segment == patch) {
        patch_sent++;
        return transfer_error;
    }
    nvm_sent++;
    return 0;
}
static int qca_inject_cmd_complete_event(struct hci_dev *h) { return 0; }
static u32 get_soc_ver(u32 soc_id, u16 rom_ver) { return (soc_id << 16) | rom_ver; }
static void qca_send_patch_config_cmd(struct hci_dev *h) {}
static void qca_read_fw_board_id(struct hci_dev *h, u16 *boardid) {}
static void qca_get_nvm_name_by_board(char *name, size_t len, const char *stem,
                                     enum qca_btsoc_type type,
                                     struct qca_btsoc_version ver, u8 rom, u16 id) {}
static int qca_disable_soc_logging(struct hci_dev *h) { return 0; }
static void hci_set_msft_opcode(struct hci_dev *h, int opcode) {}
static int __hci_reset_sync(struct hci_dev *h) { resets++; return 0; }
static int qca_read_fw_build_info(struct hci_dev *h) { return 0; }
static int qca_check_bdaddr(struct hci_dev *h, struct qca_fw_config *c) { return 0; }
static void msleep(int ms) {}
'''

QCA_FW_TEST = r'''
int main(void)
{
    struct hci_dev hdev = {};
    struct qca_btsoc_version ver = {};
    bool rom;
    int ret;

    patch_error = -ENOENT;
    CALL_SETUP
    assert(ret == -ENOENT && rom && !patch_sent && !resets);

    patch_error = 0;
    nvm_error = -ENOENT;
    CALL_SETUP
    assert(ret == -ENOENT && !rom && patch_sent == 1 && !nvm_sent && !resets);

    nvm_error = -EAGAIN;
    CALL_SETUP
    assert(ret == -EAGAIN && !rom && patch_sent == 2 && !nvm_sent && !resets);

    nvm_error = 0;
    transfer_error = -EAGAIN;
    CALL_SETUP
    assert(ret == -EAGAIN && !rom && patch_sent == 3 && !nvm_sent && !resets);

    transfer_error = 0;
    CALL_SETUP
    assert(ret == 0 && !rom && patch_sent == 4 && nvm_sent == 1 && resets == 1);
    return 0;
}
'''


QCA_IBS_STUBS = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <errno.h>
#include <stddef.h>

typedef uint8_t u8;
enum { HCI_IBS_TX_ASLEEP, HCI_IBS_TX_WAKING, HCI_IBS_TX_AWAKE };
enum { QCA_SUSPENDING };
enum { HCI_IBS_WAKE_IND = 0xfd, HCI_IBS_WAKE_ACK = 0xfc };
#define GFP_ATOMIC 0
#define BT_DBG(...) do {} while (0)
#define BT_ERR(...) do {} while (0)
#define bt_dev_err_ratelimited(...) (errors++)
#define spin_lock_irqsave(lock, flags) ((flags) = 0)
#define spin_unlock_irqrestore(lock, flags) ((void)(flags))
#define msecs_to_jiffies(ms) (ms)

struct sk_buff { u8 data; };
struct queue { int count; };
struct qca_data {
    int hci_ibs_lock, tx_ibs_state, wake_ack_pending, ibs_recv_wacks;
    int wake_retrans_timer, tx_idle_timer, tx_idle_delay;
    unsigned long flags;
    struct queue txq, tx_wait_q;
};
struct hci_uart { struct qca_data *priv; };
static unsigned long jiffies;
static bool alloc_fails;
static int errors, wakeups;
static struct sk_buff packet;

static struct sk_buff *bt_skb_alloc(int len, int flags)
{
    return alloc_fails ? NULL : &packet;
}
static void skb_put_u8(struct sk_buff *s, u8 byte) { s->data = byte; }
static struct sk_buff *skb_dequeue(struct queue *q)
{
    if (!q->count)
        return NULL;
    q->count--;
    return &packet;
}
static void skb_queue_tail(struct queue *q, struct sk_buff *s) { q->count++; }
static void timer_delete(int *timer) { *timer = 0; }
static void mod_timer(int *timer, unsigned long timeout) { *timer = timeout; }
static void hci_uart_tx_wakeup(struct hci_uart *hu) { wakeups++; }
static bool test_bit(int n, unsigned long *v) { return *v & (1UL << n); }
'''

QCA_IBS_TEST = r'''
int main(void)
{
    struct qca_data qca = { .tx_ibs_state = HCI_IBS_TX_ASLEEP, .tx_idle_delay = 10 };
    struct hci_uart hu = { .priv = &qca };

    device_woke_up(&hu);
    assert(errors == 1 && qca.tx_ibs_state == HCI_IBS_TX_ASLEEP);

    qca.tx_ibs_state = HCI_IBS_TX_WAKING;
    qca.tx_wait_q.count = 1;
    assert(send_hci_ibs_cmd(HCI_IBS_WAKE_IND, &hu) == 0);
    assert(send_hci_ibs_cmd(HCI_IBS_WAKE_IND, &hu) == 0);
    device_woke_up(&hu);
    assert(qca.tx_ibs_state == HCI_IBS_TX_AWAKE && !qca.tx_wait_q.count);
    assert(qca.txq.count == 3 && qca.tx_idle_timer == 10 && errors == 1);
    device_woke_up(&hu);
    assert(qca.tx_ibs_state == HCI_IBS_TX_AWAKE && errors == 1);

    assert(send_hci_ibs_cmd(HCI_IBS_WAKE_IND, &hu) == 0);
    qca.tx_ibs_state = HCI_IBS_TX_ASLEEP;
    device_woke_up(&hu);
    assert(qca.tx_ibs_state == HCI_IBS_TX_ASLEEP && errors == 1);

    alloc_fails = true;
    assert(send_hci_ibs_cmd(HCI_IBS_WAKE_IND, &hu) == -ENOMEM);
    device_woke_up(&hu);
    assert(errors == 2);

    alloc_fails = false;
    assert(send_hci_ibs_cmd(HCI_IBS_WAKE_IND, &hu) == 0);
    qca.tx_ibs_state = 42;
    device_woke_up(&hu);
    assert(qca.tx_ibs_state == 42 && errors == 3 && wakeups == 6);
    return 0;
}
'''


QCA_TX_STUBS = r'''
#include <assert.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <errno.h>

typedef uint8_t u8;
enum { HCI_UART_PROTO_READY, HCI_UART_SENDING, HCI_UART_TX_WAKEUP };
enum { HCI_COMMAND_PKT = 1, HCI_ACLDATA_PKT, HCI_SCODATA_PKT };
enum qca_btsoc_type {
    QCA_QCA6390, QCA_WCN3950, QCA_WCN3988, QCA_WCN3990, QCA_WCN3991,
    QCA_WCN3998, QCA_WCN6750, QCA_WCN6855, QCA_WCN7850,
};
#define CMD_TRANS_TIMEOUT 100
#define QCA_BAUDRATE_3200000 15
#define GFP_KERNEL 0
#define BT_DBG(...) do {} while (0)
#define bt_dev_err(...) do {} while (0)
#define READ_ONCE(value) (value)
#define WRITE_ONCE(value, new) ((value) = (new))
#define container_of(ptr, type, field) ((type *)((char *)(ptr) - offsetof(type, field)))

struct completion { bool done; };
struct sk_buff { struct sk_buff *next; int len, type; u8 data[8]; };
struct queue { struct sk_buff *head, *tail; };
struct work_struct { bool disabled, pending; };
struct serdev_device { int unused; };
struct hci_uart;
struct hci_dev {
    struct hci_uart *hu;
    int (*flush)(struct hci_dev *);
    struct { int cmd_tx, acl_tx, sco_tx, byte_tx, err_tx; } stat;
};
struct uart_proto {
    struct sk_buff *(*dequeue)(struct hci_uart *);
    int (*flush)(struct hci_uart *);
    void (*tx_done)(struct hci_uart *, struct sk_buff *, int);
};
struct qca_data {
    struct queue txq;
    struct completion baudrate_tx_done;
    struct sk_buff *baudrate_skb;
    int baudrate_tx_status;
};
struct tty_struct;
struct tty_port_operations {
    int (*drain)(struct tty_struct *tty, long timeout);
};
struct tty_port { const struct tty_port_operations *ops; };
struct tty_struct { struct tty_port *port; };
struct hci_uart {
    struct work_struct write_work;
    struct serdev_device *serdev;
    struct hci_dev *hdev;
    struct qca_data *priv;
    struct tty_struct *tty;
    const struct uart_proto *proto;
    unsigned long flags, tx_state;
    struct sk_buff *tx_skb;
};

static struct hci_uart *uart;
static int live, calls, polls, flushes, drained, settle, drain_error, write_error;
static bool wake, blocked;
static u8 accepted[24];
static size_t accepted_len;

static void hci_uart_write_work(struct work_struct *work);
static void set_bit(int bit, unsigned long *v) { *v |= 1UL << bit; }
static void clear_bit(int bit, unsigned long *v) { *v &= ~(1UL << bit); }
static bool test_bit(int bit, unsigned long *v) { return *v & (1UL << bit); }
static struct hci_uart *hci_get_drvdata(struct hci_dev *hdev) { return hdev->hu; }
static enum qca_btsoc_type qca_soc_type(struct hci_uart *hu) { return QCA_QCA6390; }
static void reinit_completion(struct completion *c) { c->done = false; }
static void complete(struct completion *c) { c->done = true; }

static void hci_uart_tx_wakeup(struct hci_uart *hu)
{
    set_bit(HCI_UART_TX_WAKEUP, &hu->tx_state);
    set_bit(HCI_UART_SENDING, &hu->tx_state);
    if (!hu->write_work.disabled)
        hu->write_work.pending = true;
}

static void run_worker(void)
{
    assert(uart->write_work.pending && !uart->write_work.disabled);
    uart->write_work.pending = false;
    hci_uart_write_work(&uart->write_work);
}

static unsigned long wait_for_completion_timeout(struct completion *c,
                                                  unsigned long timeout)
{
    assert(timeout == CMD_TRANS_TIMEOUT);
    run_worker();
    if (!c->done && wake) {
        blocked = false;
        hci_uart_tx_wakeup(uart);
        run_worker();
    }
    return c->done;
}

static void usleep_range(int min, int max)
{
    assert(++polls < CMD_TRANS_TIMEOUT);
    if (uart->write_work.pending)
        run_worker();
}

static void msleep(int delay)
{
    assert(delay == 300);
    settle++;
}

static void disable_work_sync(struct work_struct *work)
{
    work->disabled = true;
    work->pending = false;
}
static void enable_work(struct work_struct *work) { work->disabled = false; }

static struct sk_buff *bt_skb_alloc(size_t len, int flags)
{
    struct sk_buff *s = calloc(1, sizeof(*s));
    assert(s && len <= sizeof(s->data));
    live++;
    return s;
}
static void kfree_skb(struct sk_buff *s)
{
    if (!s)
        return;
    live--;
    free(s);
}
static void skb_put_data(struct sk_buff *s, const u8 *data, size_t len)
{
    memcpy(s->data, data, len);
    s->len = len;
}
static void skb_pull(struct sk_buff *s, int len)
{
    assert(len >= 0 && len <= s->len);
    s->len -= len;
    memmove(s->data, s->data + len, s->len);
}
#define hci_skb_pkt_type(skb) ((skb)->type)

static void skb_queue_tail(struct queue *q, struct sk_buff *s)
{
    if (q->tail)
        q->tail->next = s;
    else
        q->head = s;
    q->tail = s;
}
static bool skb_queue_empty(struct queue *q) { return !q->head; }
static struct sk_buff *dequeue(struct hci_uart *hu)
{
    struct queue *q = &hu->priv->txq;
    struct sk_buff *s = q->head;

    if (s && !(q->head = s->next))
        q->tail = NULL;
    return s;
}
static int flush_proto(struct hci_uart *hu)
{
    struct sk_buff *s;
    while ((s = dequeue(hu)))
        kfree_skb(s);
    return 0;
}

static int serdev_device_write_buf(struct serdev_device *dev, const u8 *data, int len)
{
    assert(len > 0);
    if (write_error)
        return write_error;

    if (++calls == 1 && blocked)
        len = 1;
    else if (blocked)
        return 0;

    assert(accepted_len + len <= sizeof(accepted));
    memcpy(accepted + accepted_len, data, len);
    accepted_len += len;
    return len;
}

static void serdev_device_write_flush(struct serdev_device *dev)
{
    assert(uart->write_work.disabled);
    flushes++;
    accepted_len = 0;
}

static int serdev_device_drain(struct serdev_device *dev, long timeout)
{
    assert(timeout == CMD_TRANS_TIMEOUT && !uart->tx_skb);
    assert(accepted_len >= 5);
    drained++;
    return drain_error;
}
static void serdev_device_wait_until_sent(struct serdev_device *dev, long timeout)
{
    assert(!"QCA6390 cannot use an unverified transmitter drain");
}
static void tty_wait_until_sent(struct tty_struct *tty, long timeout)
{
    assert(!"QCA6390 uses serdev");
}
'''

QCA_TX_TEST = r'''
int main(void)
{
    struct qca_data qca = {};
    struct hci_dev hdev = { .flush = hci_uart_flush };
    struct serdev_device serdev;
    const struct uart_proto proto = {
        .dequeue = dequeue, .flush = flush_proto, .tx_done = TX_DONE,
    };
    struct hci_uart hu = { .hdev = &hdev, .priv = &qca, .serdev = &serdev,
                           .proto = &proto };
    struct sk_buff *previous = bt_skb_alloc(3, GFP_KERNEL);
    const u8 prior[] = { 1, 2, 3 };
    const u8 command[] = { 0x01, 0x48, 0xfc, 0x01, 0x0e };

    uart = hdev.hu = &hu;
    set_bit(HCI_UART_PROTO_READY, &hu.flags);
    skb_put_data(previous, prior, sizeof(prior));
    hu.tx_skb = previous;

    blocked = true;
    assert(qca_set_baudrate(&hdev, 14) == -ETIMEDOUT);
    assert(!live && !hu.tx_skb && !qca.baudrate_skb && !qca.txq.head);
    assert(!drained && !settle && flushes == 1);

    /* A late write-wakeup must not retransmit any part of the old command. */
    hci_uart_tx_wakeup(&hu);
    run_worker();
    assert(!accepted_len && !live);

    /* A partial write of the baudrate command can finish on a wakeup. */
    calls = 0;
    wake = true;
    assert(qca_set_baudrate(&hdev, 14) == 0);
    assert(accepted_len == sizeof(command) && !memcmp(accepted, command, sizeof(command)));
    assert(!live && !hu.tx_skb && drained == 1 && settle == 1 && flushes == 1);

    drain_error = -ETIMEDOUT;
    assert(qca_set_baudrate(&hdev, 14) == -ETIMEDOUT);
    assert(!live && !accepted_len && drained == 2 && settle == 1 && flushes == 2);

    drain_error = -EOPNOTSUPP;
    assert(qca_set_baudrate(&hdev, 14) == -EOPNOTSUPP);
    assert(!live && !accepted_len && drained == 3 && settle == 1 && flushes == 3);

    write_error = -EIO;
    assert(qca_set_baudrate(&hdev, 14) == -EIO);
    assert(!live && !accepted_len && hdev.stat.err_tx == 1 && flushes == 4);
    return 0;
}
'''


GENI_TX_STUBS = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>

#define SE_GENI_STATUS 0
#define SE_GENI_TX_FIFO_STATUS 1
#define M_GENI_CMD_ACTIVE 1
#define TIOCSER_TEMT 1

struct uart_port { uint32_t *membase; };
static uint32_t readl(const uint32_t *reg) { return *reg; }
'''

GENI_TX_TEST = r'''
int main(void)
{
    uint32_t regs[] = { M_GENI_CMD_ACTIVE, 0 };
    struct uart_port port = { .membase = regs };

    /* The last byte may still be on the wire after the FIFO empties. */
    assert(!qcom_geni_serial_tx_empty(&port));
    regs[SE_GENI_STATUS] = 0;
    regs[SE_GENI_TX_FIFO_STATUS] = 1;
    assert(!qcom_geni_serial_tx_empty(&port));
    regs[SE_GENI_TX_FIFO_STATUS] = 0;
    assert(qcom_geni_serial_tx_empty(&port) == TIOCSER_TEMT);
    return 0;
}
'''


if __name__ == "__main__":
    unittest.main()
