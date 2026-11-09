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
                        "-Wno-unused-function", str(src), "-o", str(exe)], check=True)
        result = subprocess.run([str(exe)], capture_output=True, text=True)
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


if __name__ == "__main__":
    gpu_cleanup()
    gpu_regulators()
