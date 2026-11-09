#!/usr/bin/env python3
"""Fault-injection tests against functions extracted from the kernel sources.

Host shims replace hardware/kernel services; resource and state transitions
come directly from edited C. Negative controls must fail the same behavioral
checks, proving each harness exercises its bug.
"""
from pathlib import Path
import os
import re
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[2]
CC = os.environ.get("HOSTCC", "cc")


def function(source, name):
    """Extract a complete C function, retaining its original definition/body."""
    match = re.search(r"(?:^|\n)(?:static )?(?:inline )?(?:[\w*]+\s+)+" +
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


def run_c(name, source, negative=False):
    with tempfile.TemporaryDirectory(prefix="lmi-media-test-") as path:
        src = Path(path) / "test.c"
        exe = Path(path) / "test"
        src.write_text(source)
        subprocess.run([CC, "-std=gnu11", "-Wall", "-Wextra", "-Werror",
                        "-Wno-unused-parameter", "-Wno-sign-compare",
                        "-Wno-unused-function", "-pthread", str(src), "-o", str(exe)], check=True)
        result = subprocess.run([str(exe)], capture_output=True, text=True, timeout=15)
        if (result.returncode == 0) == negative:
            raise AssertionError(f"{name}: unexpected result {result.returncode}\n"
                                 f"{result.stdout}{result.stderr}")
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
    if (bo_puts != 1 || double_puts || ring_puts != 1 || worker_puts != 1)
        return 1;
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
    run_c("GPU original double-put regression", shim + mutant + cleanup + main, negative=True)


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
            if (ret != expected) return 1;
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
    run_c("GPU swallowed regulator failures", shim + mutant + tail, negative=True)


def panel_recovery():
    source = (ROOT / "drivers/gpu/drm/panel/panel-samsung-ams667uu01.c").read_text()
    names = ["ams667uu01_power_on", "ams667uu01_power_off", "ams667uu01_esd_active",
             "ams667uu01_esd_wait_locked", "ams667uu01_esd_recover",
             "ams667uu01_prepare", "ams667uu01_unprepare", "ams667uu01_stop",
             "ams667uu01_bl_update"]
    funcs = "\n".join(function(source, n) for n in names)
    shim = COMMON + r'''
#include <pthread.h>
#include <stddef.h>
typedef uint16_t u16;
#define container_of(p, type, member) ((type *)((char *)(p) - offsetof(type, member)))
#define AMS667UU01_ESD_MAX_RECOVERIES 3
#define AMS667UU01_NUM_SUPPLIES 2
#define usleep_range(...) ((void)0)
#define dev_err(...) ((void)0)
#define dev_dbg(...) ((void)0)
#define dev_err_ratelimited(...) ((void)0)
struct work_struct { int dummy; };
struct mutex { pthread_mutex_t mutex; };
struct completion { pthread_mutex_t mutex; pthread_cond_t cond; bool done; };
struct mipi_dsi_device { int dev; void *data; };
struct drm_panel { void *ctx; };
struct backlight_device { void *data; u16 brightness; };
struct ams667uu01 {
    struct drm_panel panel;
    struct mipi_dsi_device *dsi;
    void *supplies;
    struct mutex lock;
    bool powered, enabled, stopping, recovering;
    struct completion recovery_done;
    u16 brightness;
    void *esd_gpio;
    int esd_irq;
    bool esd_armed, esd_forced;
    unsigned int esd_recoveries, esd_arm_retries;
    struct work_struct esd_recover_work, esd_arm_work;
};
static pthread_mutex_t event_lock = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t event_cond = PTHREAD_COND_INITIALIZER;
static bool block_on, on_blocked, release_on, update_done, fail_latest;
static unsigned int waiters;
static int hardware_brightness, enables, disables, enable_error, scheduled, update_ret;
static void mutex_lock(struct mutex *m) { assert(!pthread_mutex_lock(&m->mutex)); }
static void mutex_unlock(struct mutex *m) { assert(!pthread_mutex_unlock(&m->mutex)); }
static void reinit_completion(struct completion *c)
{ pthread_mutex_lock(&c->mutex); c->done = false; pthread_mutex_unlock(&c->mutex); }
static void complete_all(struct completion *c)
{ pthread_mutex_lock(&c->mutex); c->done = true; pthread_cond_broadcast(&c->cond);
  pthread_mutex_unlock(&c->mutex); }
static void wait_for_completion(struct completion *c)
{
    pthread_mutex_lock(&event_lock);
    waiters++; pthread_cond_broadcast(&event_cond);
    pthread_mutex_unlock(&event_lock);
    pthread_mutex_lock(&c->mutex);
    while (!c->done) pthread_cond_wait(&c->cond, &c->mutex);
    pthread_mutex_unlock(&c->mutex);
}
static int regulator_bulk_enable(unsigned int n, void *supplies)
{ if (enable_error) return enable_error; enables++; return 0; }
static void regulator_bulk_disable(unsigned int n, void *supplies) { disables++; }
static void ams667uu01_hw_reset(struct ams667uu01 *ctx) { }
static void ams667uu01_assert_reset(struct ams667uu01 *ctx) { }
static int ams667uu01_write_brightness(struct ams667uu01 *ctx, u16 brightness)
{
    if (fail_latest && brightness == 200) return -EIO;
    hardware_brightness = brightness;
    return 0;
}
static int ams667uu01_on(struct ams667uu01 *ctx, u16 brightness)
{
    int ret = ams667uu01_write_brightness(ctx, brightness);
    pthread_mutex_lock(&event_lock);
    if (block_on) {
        on_blocked = true; pthread_cond_broadcast(&event_cond);
        while (!release_on) pthread_cond_wait(&event_cond, &event_lock);
    }
    pthread_mutex_unlock(&event_lock);
    return ret;
}
static int ams667uu01_off(struct ams667uu01 *ctx) { return 0; }
static int gpiod_get_value_cansleep(void *gpio) { return 1; }
static void ams667uu01_esd_disarm(struct ams667uu01 *ctx) { ctx->esd_armed = false; }
static void ams667uu01_esd_schedule_arm(struct ams667uu01 *ctx) { scheduled++; }
static void synchronize_irq(int irq) { }
static void cancel_work_sync(struct work_struct *work) { }
static void cancel_delayed_work_sync(struct work_struct *work) { }
static struct ams667uu01 *to_ams667uu01(struct drm_panel *p) { return p->ctx; }
static void *bl_get_data(struct backlight_device *bl) { return bl->data; }
static void *mipi_dsi_get_drvdata(struct mipi_dsi_device *dsi) { return dsi->data; }
static u16 backlight_get_brightness(struct backlight_device *bl) { return bl->brightness; }
'''
    main = r'''
static void *recover_thread(void *data)
{ struct ams667uu01 *ctx = data; ams667uu01_esd_recover(&ctx->esd_recover_work); return NULL; }
static void *update_thread(void *data)
{
    update_ret = ams667uu01_bl_update(data);
    pthread_mutex_lock(&event_lock); update_done = true;
    pthread_cond_broadcast(&event_cond); pthread_mutex_unlock(&event_lock);
    return NULL;
}
static void *stop_thread(void *data) { ams667uu01_stop(data); return NULL; }
static int one_cycle(int scenario)
{
    struct mipi_dsi_device dsi = {0};
    struct ams667uu01 ctx = {
        .dsi = &dsi, .powered = true, .enabled = true, .brightness = 100,
        .esd_gpio = (void *)1, .esd_armed = true,
        .lock = { PTHREAD_MUTEX_INITIALIZER },
        .recovery_done = { PTHREAD_MUTEX_INITIALIZER, PTHREAD_COND_INITIALIZER, false }
    };
    struct backlight_device bl = { &dsi, 200 };
    pthread_t recover, update, stop;
    ctx.panel.ctx = &ctx; dsi.data = &ctx;
    block_on = true; on_blocked = release_on = update_done = false;
    waiters = 0; hardware_brightness = 100;
    enables = disables = enable_error = scheduled = update_ret = 0;
    fail_latest = scenario == 3;
    assert(!pthread_create(&recover, NULL, recover_thread, &ctx));
    pthread_mutex_lock(&event_lock);
    while (!on_blocked) pthread_cond_wait(&event_cond, &event_lock);
    pthread_mutex_unlock(&event_lock);
    assert(!pthread_create(&update, NULL, update_thread, &bl));
    pthread_mutex_lock(&event_lock);
    while (!waiters && !update_done) pthread_cond_wait(&event_cond, &event_lock);
    bool returned_early = update_done;
    pthread_mutex_unlock(&event_lock);
    if (scenario == 1) {
        assert(!pthread_create(&stop, NULL, stop_thread, &ctx));
        pthread_mutex_lock(&event_lock);
        while (waiters < 2) pthread_cond_wait(&event_cond, &event_lock);
        pthread_mutex_unlock(&event_lock);
    } else if (scenario == 2) {
        mutex_lock(&ctx.lock); ctx.enabled = false; mutex_unlock(&ctx.lock);
    }
    pthread_mutex_lock(&event_lock); release_on = true;
    pthread_cond_broadcast(&event_cond); pthread_mutex_unlock(&event_lock);
    assert(!pthread_join(recover, NULL)); assert(!pthread_join(update, NULL));
    if (scenario == 1) assert(!pthread_join(stop, NULL));
    if (returned_early || ctx.recovering) return 1;
    if (scenario == 0 && (hardware_brightness != 200 || !ctx.powered || update_ret)) return 2;
    if (scenario == 1 && (ctx.powered || ctx.enabled || update_ret != -ENODEV || disables != 2)) return 3;
    if (scenario == 2) {
        if (ctx.enabled || !ctx.powered || scheduled) return 4;
        ams667uu01_unprepare(&ctx.panel);
        if (ctx.powered || disables != 2) return 5;
    }
    if (scenario == 3 && (ctx.powered || ctx.enabled || disables != 2)) return 6;
    pthread_mutex_destroy(&ctx.lock.mutex);
    pthread_mutex_destroy(&ctx.recovery_done.mutex);
    pthread_cond_destroy(&ctx.recovery_done.cond);
    return 0;
}
int main(void)
{
    for (int scenario = 0; scenario < 4; scenario++) {
        int ret = one_cycle(scenario);
        if (ret) return ret;
    }
    /* Initial prepare failure never publishes power or enables ESD. */
    struct mipi_dsi_device dsi = {0};
    struct ams667uu01 ctx = {
        .dsi = &dsi, .lock = { PTHREAD_MUTEX_INITIALIZER },
        .recovery_done = { PTHREAD_MUTEX_INITIALIZER, PTHREAD_COND_INITIALIZER, false }
    };
    ctx.panel.ctx = &ctx; enable_error = -EIO; block_on = false;
    if (ams667uu01_prepare(&ctx.panel) != -EIO || ctx.powered) return 7;
    return 0;
}
'''
    run_c("Panel recovery caches latest brightness and serializes stop/blank/failure", shim + funcs + main)
    # Reintroduce both halves of the original lost-update interleaving.
    mutant = funcs.replace("\tams667uu01_esd_wait_locked(ctx);\n\tif (ctx->stopping) {",
                           "\tif (ctx->stopping) {")
    begin = mutant.index("\t/* A backlight request may have cached")
    end = mutant.index("\tctx->powered = !ret;", begin)
    mutant = mutant[:begin] + mutant[end:]
    run_c("Panel original recovery lost-update race", shim + mutant + main, negative=True)


def afe_clock_errors():
    source = (ROOT / "sound/soc/qcom/qdsp6/q6afe.c").read_text()
    real = function(source, "q6afe_set_lpass_clock")
    shim = COMMON + r'''
#define AFE_API_VERSION_CLOCK_SET 1
#define AFE_PARAM_ID_CLOCK_SET 0x10290
#define AFE_MODULE_CLOCK_SET 0x1028f
#define AFE_CLK_TOKEN 1024
#define dev_err(...) ((void)0)
struct device { struct device *parent; void *data; };
struct q6afe { unsigned int status; };
struct afe_clk_set { unsigned int clk_set_minor_version, clk_id, clk_freq_in_hz,
                     clk_attri, clk_root, enable; };
static struct afe_clk_set sent;
static int response, calls;
static void *dev_get_drvdata(struct device *dev) { return dev->data; }
static int q6afe_set_param(struct q6afe *afe, void *port, void *data,
                          int param_id, int module_id, int psize, int token)
{
    assert(param_id == AFE_PARAM_ID_CLOCK_SET && module_id == AFE_MODULE_CLOCK_SET);
    assert(psize == sizeof(sent) && token == AFE_CLK_TOKEN && !port);
    sent = *(struct afe_clk_set *)data; calls++; return response;
}
'''
    main = r'''
int main(void)
{
    struct q6afe afe = { .status = 0x16 };
    struct device parent = { .data = &afe }, dev = { .parent = &parent };
    int errors[] = { 0, -EINVAL, -ETIMEDOUT, -ENOTCONN, -ENOMEM };
    for (unsigned int i = 0; i < ARRAY_SIZE(errors); i++) {
        for (unsigned int enable = 0; enable < 2; enable++) {
            unsigned int freq = enable ? 19200000 : 0;
            response = errors[i]; calls = 0;
            if (q6afe_set_lpass_clock(&dev, 0x30c, 1, 2, freq) != response) return 1;
            if (calls != 1 || sent.enable != enable || sent.clk_freq_in_hz != freq ||
                sent.clk_attri != 1 || sent.clk_root != 2 || sent.clk_id != 0x30c) return 2;
        }
    }
    return 0;
}
'''
    run_c("AFE clock enable/disable preserves DSP and transport errors", shim + real + main)
    mutant = real.replace("\treturn ret;", "\treturn ret == -EINVAL ? 0 : ret;")
    run_c("AFE unsupported status success exemption", shim + mutant + main, negative=True)


if __name__ == "__main__":
    gpu_cleanup()
    gpu_regulators()
    panel_recovery()
    afe_clock_errors()
