#!/usr/bin/env python3
"""Fault-injection tests against functions extracted from the kernel sources.

Host shims replace hardware/kernel services; resource and state transitions
come directly from edited C. Negative controls must fail the same behavioral
checks, proving each harness exercises its bug.
"""
from pathlib import Path
import os
import re
import importlib
import tempfile
import unittest

fixture = importlib.import_module("test-rest-fixes")
run_command = fixture.run_command

ROOT = Path(__file__).resolve().parents[2]
CC = os.environ.get("HOSTCC", "cc")


def function(source, name):
    """Extract a complete C function, retaining its original definition/body."""
    match = re.search(r"(?:^|\n)(?:static )?(?:inline )?(?:[\w*]+\s+)+(?:\*\s*)*" +
                      re.escape(name) + r"\([^;]*?\)\n\{", source)
    if not match:
        raise ValueError(f"function not found: {name}")
    brace = source.index("{", match.start())
    depth = 1
    end = brace + 1
    while depth:
        depth += (source[end] == "{") - (source[end] == "}")
        end += 1
    return source[match.start():end]


def run_c(name, source, cflags=(), *, assertion=None, status=None, marker=None):
    with tempfile.TemporaryDirectory(prefix="lmi-media-test-") as path:
        src = Path(path) / "test.c"
        exe = Path(path) / "test"
        src.write_text(source)
        run_command([CC, "-std=gnu11", "-Wall", "-Wextra", "-Werror",
                        "-Wno-unused-parameter", "-Wno-sign-compare",
                        "-Wno-unused-function", "-pthread", *cflags,
                        str(src), "-o", str(exe)], check=True, timeout=60)
        result = fixture.run_fixture(exe, assertion=assertion, status=status, marker=marker,
                                     capture_output=True)
        if result.stdout:
            print(result.stdout, end="")
        negative = assertion is not None or status is not None
        print(f"PASS {name}" + (" (negative control detected)" if negative else ""))


COMMON = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <errno.h>
#include <string.h>
#define ARRAY_SIZE(a) (sizeof(a) / sizeof((a)[0]))
#define DBG(...) ((void)0)
#define IS_ERR_OR_NULL(p) (!(p) || (uintptr_t)(p) >= (uintptr_t)-4095)
'''


def gpu_cleanup():
    source = (ROOT / "drivers/gpu/drm/msm/msm_gpu.c").read_text()
    init = function(source, "msm_gpu_init")
    failure = init[init.index("fail:"):]
    cleanup = function(source, "msm_gpu_cleanup")
    shim = COMMON + r'''
struct msm_mmu;
struct mmu_funcs { void (*detach)(struct msm_mmu *); };
struct msm_mmu { struct mmu_funcs *funcs; };
struct drm_gpuvm { struct msm_mmu *mmu; };
struct msm_gpu { const char *name; void *rb[4]; void *memptrs_bo;
    struct drm_gpuvm *vm; void *worker; void *pdev; };
static int bo_puts, double_puts, ring_puts, worker_puts;
static void msm_gem_kernel_put(void *bo, struct drm_gpuvm *vm)
{ if (!IS_ERR_OR_NULL(bo)) { bo_puts++; if (bo_puts > 1) double_puts++; } }
static void msm_ringbuffer_destroy(void *rb)
{ if (!IS_ERR_OR_NULL(rb)) ring_puts++; }
static void kthread_destroy_worker(void *worker) { assert(worker); worker_puts++; }
static void platform_set_drvdata(void *pdev, void *data) { }
static void msm_devfreq_cleanup(struct msm_gpu *gpu) { }
static void msm_perfcntr_cleanup(struct msm_gpu *gpu) { }
static struct drm_gpuvm *to_msm_vm(struct drm_gpuvm *vm) { return vm; }
static void drm_gpuvm_put(struct drm_gpuvm *vm) { }
static int init_failure(struct msm_gpu *gpu)
{
    int i, ret = -ENOMEM;
    void *pdev = NULL;
    goto fail;
'''
    main = r'''
int main(void)
{
    /* Ring allocation/perfcounter failure, followed by A6xx destroy. */
    struct msm_gpu gpu = { .memptrs_bo = (void *)0x1000,
                          .rb = { (void *)0x2000, (void *)-ENOMEM },
                          .worker = (void *)0x3000 };
    assert(init_failure(&gpu) == -ENOMEM);
    msm_gpu_cleanup(&gpu);
    assert(bo_puts == 1 && !double_puts && ring_puts == 1 && worker_puts == 1);
    /* Failure before BO allocation is safe through both cleanup paths. */
    bo_puts = double_puts = ring_puts = worker_puts = 0;
    memset(&gpu, 0, sizeof(gpu));
    assert(init_failure(&gpu) == -ENOMEM);
    msm_gpu_cleanup(&gpu);
    return bo_puts || double_puts || ring_puts || worker_puts;
}
'''
    run_c("GPU failed init + caller cleanup releases BO once", shim + failure + cleanup + main)
    mutant = failure.replace("\tgpu->memptrs_bo = NULL;\n", "")
    run_c("GPU original double-put regression", shim + mutant + cleanup + main, assertion='bo_puts == 1 && !double_puts && ring_puts == 1 && worker_puts == 1')


def gpu_regulators():
    source = (ROOT / "drivers/gpu/drm/msm/msm_gpu.c").read_text()
    block = source[source.index("\t/* Acquire regulators: */"):
                   source.index("\tplatform_set_drvdata(pdev, &gpu->adreno_smmu);")]
    shim = COMMON + r"""
#define EPROBE_DEFER 517
#define IS_ERR(p) IS_ERR_OR_NULL(p)
#define PTR_ERR(p) ((int)(intptr_t)(p))
struct platform_device { int dev; };
struct msm_gpu { void *gpu_reg, *gpu_cx; };
static int values[2], calls;
static void *devm_regulator_get_optional(void *dev, const char *name)
{ int value = values[calls++]; return (void *)(intptr_t)(value ? value : 0x1000); }
static int dev_err_probe(void *dev, int error, const char *message) { return error; }
static int acquire(struct platform_device *pdev, struct msm_gpu *gpu)
{
    int ret;
"""
    tail = r"""
    return 0;
fail:
    return ret;
}
int main(void)
{
    int errors[] = { -ENODEV, -EPROBE_DEFER, -ENOMEM, -EPERM, -EINVAL };
    struct platform_device pdev = { 0 };
    struct msm_gpu gpu;
    for (unsigned int i = 0; i < ARRAY_SIZE(errors); i++) {
        for (int supply = 0; supply < 2; supply++) {
            memset(&gpu, 0, sizeof(gpu));
            values[0] = values[1] = calls = 0;
            values[supply] = errors[i];
            int ret = acquire(&pdev, &gpu);
            int expected = errors[i] == -ENODEV ? 0 : errors[i];
            assert(ret == expected);
            if (!ret && ((supply == 0 && gpu.gpu_reg) ||
                         (supply == 1 && gpu.gpu_cx))) return 2;
            if (calls != (supply == 0 && expected ? 1 : 2)) return 3;
        }
    }
    values[0] = values[1] = -ENODEV;
    calls = 0;
    if (acquire(&pdev, &gpu) || gpu.gpu_reg || gpu.gpu_cx) return 4;
    values[0] = values[1] = calls = 0;
    return acquire(&pdev, &gpu) || !gpu.gpu_reg || !gpu.gpu_cx;
}
"""
    run_c("GPU optional supplies preserve defer/allocation/ownership errors", shim + block + tail)
    mutant = block.replace("ret != -ENODEV", "ret == -EPROBE_DEFER")
    run_c("GPU swallowed regulator failures", shim + mutant + tail, assertion='ret == expected')


def panel_recovery():
    core = importlib.import_module("test-core-fixes")
    common = core.COMMON.replace('struct mutex { bool held; };',
                                'struct mutex { bool held; pthread_mutex_t native; };')
    common = common.replace('assert(!m->held); m->held = true;',
                            'assert(!pthread_mutex_lock(&m->native)); m->held = true;')
    common = common.replace('assert(m->held); m->held = false;',
                            'assert(m->held); m->held = false; assert(!pthread_mutex_unlock(&m->native));')
    panel = core.PANEL.replace('static int init_error,',
        'static int hardware_brightness, off_calls; static bool pause_recovery = true;\n'
        'static sem_t acquiring, resume;\nstatic int init_error,')
    panel = panel.replace('on_calls++; return init_error;',
                          'on_calls++; if (!init_error) hardware_brightness = b; return init_error;')
    panel = panel.replace('return brightness_error;',
                          'if (!brightness_error) { hardware_brightness = b; } return brightness_error;')
    panel = panel.replace('return off_error;', 'off_calls++; return off_error;')
    panel = panel.replace('assert(!current->lock.held); trylocks++;',
        'if (pause_recovery) { pause_recovery=false; sem_post(&acquiring); sem_wait(&resume); } trylocks++;')
    funcs = core.panel_functions() + core.panel_core()
    main = r'''
static void *recover(void *p) {
    struct ams667uu01 *c=p; ams667uu01_esd_recover(&c->esd_recover_work.work); return NULL;
}
int main(void) {
    struct regulator rails[2]={0}; struct gpio_desc reset={1};
    struct regulator_bulk_data supplies[2]={{&rails[0],"io"},{&rails[1],"ci"}};
    struct drm_device dev={0}; struct drm_connector_state state={0};
    struct drm_connector connector={&state,&dev}; struct mipi_dsi_device dsi={0};
    struct ams667uu01 c={.panel={.funcs=&panel_funcs},.dsi=&dsi,.supplies=supplies,
        .reset_gpio=&reset,.connector=&connector,.esd_gpio=&c,.monitoring=true,.brightness=100};
    struct backlight_device bl={&dsi,200}; current=&c; dsi.ctx=&c;
    drm_panel_prepare(&c.panel); drm_panel_enable(&c.panel);
    assert(hardware_brightness==100 && rails[0].refs==1 && rails[1].refs==1);
    brightness_error=-EIO;
    assert(ams667uu01_bl_update(&bl)==-EIO && hardware_brightness==100 && c.brightness==200);
    brightness_error=0;
    sem_init(&acquiring,0,0); sem_init(&resume,0,0); pthread_t worker;
    assert(!pthread_create(&worker,NULL,recover,&c)); sem_wait(&acquiring);
    // A fault has been latched. Cache the newest request while KMS is busy,
    // report the I/O error, and apply it only on an explicit normal modeset.
    assert(ams667uu01_bl_update(&bl)==-EIO && c.brightness==200 && hardware_brightness==100);
    bl.brightness=300;
    assert(ams667uu01_bl_update(&bl)==-EIO && c.brightness==300 && hardware_brightness==100);
    sem_post(&resume); assert(!pthread_join(worker,NULL));
    assert(notifications==1 && state.link_status==DRM_MODE_LINK_STATUS_BAD && !c.recovery_requested);
    assert(c.powered && c.enabled && c.last_error==-EIO && on_calls==1);
    drm_panel_disable(&c.panel); drm_panel_unprepare(&c.panel);
    assert(!off_calls && reset.value && !rails[0].refs && !rails[1].refs);
    bl.brightness=400;
    assert(ams667uu01_bl_update(&bl)==-EIO && c.brightness==400 && hardware_brightness==100);
    drm_panel_prepare(&c.panel); drm_panel_enable(&c.panel);
    assert(hardware_brightness==400 && !c.last_error && c.powered && c.enabled);
    assert(rails[0].refs==1 && rails[1].refs==1 && on_calls==2);
    c.esd_recover_work.queued=c.esd_arm_work.queued=true;
    ams667uu01_stop(&c);
    assert(c.stopping && !c.powered && !c.enabled && !c.connector);
    assert(!c.esd_recover_work.queued && !c.esd_arm_work.queued);
    assert(!c.supplies_enabled && !rails[0].refs && !rails[1].refs);
    assert(ams667uu01_bl_update(&bl)==-ENODEV);
    puts("real panel concurrent brightness cache, BAD notification, normal modeset restore, stop drain PASS");
}
'''
    prefix = importlib.import_module("test-rest-fixes").BOUNDED_PTHREAD + common + panel
    run_c("Panel real recovery/brightness/lifecycle", prefix + funcs + main)
    for label, old, expected in (
        ('Panel lost concurrent brightness', 'ctx->brightness = brightness;',
         'ams667uu01_bl_update(&bl)==-EIO && hardware_brightness==100 && c.brightness==200'),
        ('Panel teardown allows requests', 'ctx->stopping = true;',
         'c.stopping && !c.powered && !c.enabled && !c.connector'),
        ('Panel missing BAD notification', 'drm_sysfs_connector_hotplug_event(connector);',
         'notifications==1 && state.link_status==DRM_MODE_LINK_STATUS_BAD && !c.recovery_requested'),
        ('Faulted panel sends DCS sleep', ' && !ctx->last_error',
         '!off_calls && reset.value && !rails[0].refs && !rails[1].refs'),
    ):
        mutant = funcs.replace(old, '', 1)
        assert mutant != funcs
        run_c(label, prefix + mutant + main, assertion=expected)
    run_c("Panel retained supply-failure and uncertain-unwind vectors",
          prefix + core.panel_functions() + core.PANEL_TEST)


if __name__ == "__main__":
    # Keep independent modules running after a failure; no missing entry is a SKIP.
    checks = (gpu_cleanup, gpu_regulators, panel_recovery)
    suite = unittest.TestSuite(unittest.FunctionTestCase(check, description=check.__name__)
                               for check in checks)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    failures = len(result.failures) + len(result.errors)
    print(f"GATE pass={result.testsRun - failures - len(result.skipped)} "
          f"fail={failures} skip={len(result.skipped)}")
    raise SystemExit(0 if result.wasSuccessful() else 1)
