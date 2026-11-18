#!/usr/bin/env python3
"""Fault-injection tests against functions extracted from the kernel sources.

Host shims replace hardware/kernel services; resource and state transitions
come directly from edited C. Negative controls must fail the same behavioral
checks, proving each harness exercises its bug.
"""
from pathlib import Path
import os
import re
import signal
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
        'static int hardware_brightness; static bool pause_recovery = true;\n'
        'static sem_t acquiring, resume;\nstatic int init_error,')
    panel = panel.replace('on_calls++; return init_error;',
                          'on_calls++; if (!init_error) hardware_brightness = b; return init_error;')
    panel = panel.replace('return brightness_error;',
                          'if (!brightness_error) { hardware_brightness = b; } return brightness_error;')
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
    ):
        mutant = funcs.replace(old, '')
        assert mutant != funcs
        run_c(label, prefix + mutant + main, assertion=expected)
    run_c("Panel retained supply-failure and uncertain-unwind vectors",
          prefix + core.panel_functions() + core.PANEL_TEST)


def apr_receive_boundaries():
    source = (ROOT / "drivers/soc/qcom/apr.c").read_text()
    header = (ROOT / "include/linux/soc/qcom/apr.h").read_text()
    # Use the actual wire header and signed response layout, including macros.
    wire_types = header[header.index("#define APR_HDR_LEN"):header.index("struct gpr_hdr")]
    receive = function(source, "apr_callback")
    dispatch = function(source, "apr_do_rx_callback")
    shim = COMMON + r'''
#include <stddef.h>
#include <sys/mman.h>
#include <unistd.h>
typedef uint32_t u32;
#define __packed __attribute__((packed))
#define APR_DOMAIN_MAX 6
#define APR_SVC_MAX 0x17
#define GFP_ATOMIC 0
struct device { void *data; };
struct apr_driver;
struct apr_device { const struct apr_driver *driver; };
struct pkt_router_svc { struct apr_device *adev; };
struct list_head { int unused; };
struct apr_rx_buf { struct list_head node; int len; uint8_t buf[]; };
struct packet_router { struct device *dev; int svcs_lock, svcs_idr,
                      rx_list, rx_work, svcs_srcu; void *rxwq; bool rx_enabled; };
struct rpmsg_device { struct device dev; };
static int apr_rx_lock;
static struct pkt_router_svc service;
static unsigned int deliveries, allocations, queued;
static struct apr_rx_buf *received;
static int expected_size;
static void *expected_payload;
#define spin_lock_irqsave(lock, flags) ((void)(lock), (flags) = 0)
#define spin_unlock_irqrestore(lock, flags) ((void)(lock), (void)(flags))
#define dev_err(...) ((void)0)
#define svc_to_apr_device(s) ((s)->adev)
#define kfree(p) free(p)
static int srcu_read_lock(int *s) { return 0; }
static void srcu_read_unlock(int *s, int idx) { }
static void *dev_get_drvdata(struct device *d) { return d->data; }
static void *idr_find(int *idr, unsigned int id) { return &service; }
static void *allocate(size_t n) { allocations++; return calloc(1, n); }
#define kzalloc_flex(obj, member, n, flags) allocate(sizeof(obj) + (n))
static void list_add_tail(struct list_head *node, int *head)
{ received = (struct apr_rx_buf *)((char *)node - offsetof(struct apr_rx_buf, node)); }
static void queue_work(void *q, int *work) { queued++; }
'''
    callbacks = r'''
struct apr_driver { int (*callback)(struct apr_device *, const struct apr_resp_pkt *); };
static int callback(struct apr_device *adev, const struct apr_resp_pkt *response)
{
    deliveries++;
    assert(response->payload_size == expected_size);
    assert(response->payload == expected_payload);
    if (expected_size) assert(*(uint32_t *)response->payload == 0x55aa);
    assert(response->hdr.token == 0x123 && response->hdr.opcode == 0x456);
    return 0;
}
'''
    main = r'''
int main(void)
{
    struct apr_driver driver = { .callback = callback };
    struct apr_device adev = { .driver = &driver };
    struct device dev = {};
    struct packet_router apr = { .dev = &dev, .rx_enabled = true };
    struct rpmsg_device rpdev = { .dev.data = &apr };
    service.adev = &adev;
    long page = sysconf(_SC_PAGESIZE);
    char *area = mmap(NULL, page * 2, PROT_READ | PROT_WRITE,
                      MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    assert(area != MAP_FAILED && !mprotect(area + page, page, PROT_NONE));
    int lengths[] = { INT32_MIN, -4, -1, 0, APR_HDR_SIZE - 1 };
    for (unsigned int i = 0; i < ARRAY_SIZE(lengths); i++) {
        /* Keep the struct aligned; zero/negative buffers end at the guard page. */
        int available = lengths[i] > 0 ? (lengths[i] + 3) & ~3 : 0;
        struct apr_rx_buf *short_buf = (void *)(area + page - available - offsetof(struct apr_rx_buf, buf));
        short_buf->len = lengths[i];
        if (available) memset(short_buf->buf, 0, available);
        fputs("APR truncated header guard\n", stderr);
        assert(apr_do_rx_callback(&apr, short_buf) == -EINVAL);
        assert(apr_callback(&rpdev, area + page, lengths[i], NULL, 0) == -EINVAL);
        assert(!deliveries && !allocations && !queued);
    }
    struct apr_rx_buf *buf = calloc(1, sizeof(*buf) + 64);
    assert(buf);
    struct apr_hdr *hdr = (void *)buf->buf;
    /* Exercise the actual ingress -> queued frame -> parser path as well. */
    hdr->hdr_field = APR_HDR_FIELD(APR_MSG_TYPE_CMD_RSP, APR_HDR_LEN(APR_HDR_SIZE + 8), APR_PKT_VER);
    buf->len = hdr->pkt_size = APR_HDR_SIZE + 4;
    assert(!apr_callback(&rpdev, hdr, buf->len, NULL, 0));
    int rejected = apr_do_rx_callback(&apr, received);
    printf("wire_len=%d hdr_size=%d dispatch=%d deliveries=%u\n", buf->len,
           (int)APR_HDR_FIELD_SIZE_BYTES(hdr->hdr_field), rejected, deliveries);
    assert(rejected == -EINVAL && !deliveries);
    free(received); allocations = queued = 0;
    hdr->hdr_field = APR_HDR_FIELD(APR_MSG_TYPE_CMD_RSP, APR_HDR_LEN(APR_HDR_SIZE), APR_PKT_VER);
    hdr->token = 0x123; hdr->opcode = 0x456;
    buf->len = hdr->pkt_size = APR_HDR_SIZE;
    /* A header-only frame has a NULL payload and reaches the service. */
    expected_size = 0; expected_payload = NULL;
    assert(!apr_callback(&rpdev, hdr, buf->len, NULL, 0));
    assert(allocations == 1 && queued == 1 && received);
    assert(!apr_do_rx_callback(&apr, received) && deliveries == 1);
    free(received);
    /* Reject headers extending beyond the packet before invoking a callback. */
    hdr->hdr_field = APR_HDR_FIELD(APR_MSG_TYPE_CMD_RSP, APR_HDR_LEN(APR_HDR_SIZE + 4), APR_PKT_VER);
    assert(apr_do_rx_callback(&apr, buf) == -EINVAL && deliveries == 1);
    buf->len = hdr->pkt_size = APR_HDR_SIZE + 4;
    assert(!apr_do_rx_callback(&apr, buf) && deliveries == 2);
    /* Optional headers are skipped; all payload bytes stay within the frame. */
    buf->len = hdr->pkt_size = APR_HDR_SIZE + 8;
    expected_size = 4; expected_payload = buf->buf + APR_HDR_SIZE + 4;
    *(uint32_t *)expected_payload = 0x55aa;
    assert(!apr_do_rx_callback(&apr, buf) && deliveries == 3);
    hdr->pkt_size--;
    assert(apr_do_rx_callback(&apr, buf) == -EINVAL && deliveries == 3);
    hdr->pkt_size = buf->len;
    hdr->hdr_field = APR_HDR_FIELD(APR_MSG_TYPE_CMD_RSP, APR_HDR_LEN(APR_HDR_SIZE - 4), APR_PKT_VER);
    assert(apr_do_rx_callback(&apr, buf) == -EINVAL && deliveries == 3);
    free(buf); assert(!munmap(area, page * 2));
    return 0;
}
'''
    prefix = shim + wire_types + callbacks
    flags = ("-fsanitize=undefined", "-fno-sanitize-recover=all", "-ftrivial-auto-var-init=pattern")
    run_c("APR signed RX/header bounds, optional headers and zero-payload NULL", prefix + receive + dispatch + main, cflags=flags)
    mutant = receive.replace("len < (int)APR_HDR_SIZE", "len <= APR_HDR_SIZE")
    assert mutant != receive
    run_c("APR original unsigned ingress admits negative RX length",
          prefix + mutant + dispatch + main, assertion='apr_callback(&rpdev, area + page, lengths[i], NULL, 0) == -EINVAL', cflags=flags)
    mutant = re.sub(r'\n\tif \(len < \(int\)APR_HDR_SIZE\) \{.*?\n\t\}\n', '', dispatch, flags=re.S)
    assert mutant != dispatch
    run_c("APR parser reads a truncated header before checking length",
          prefix + receive + mutant + main, status=-signal.SIGSEGV, marker='APR truncated header guard', cflags=flags)
    mutant = dispatch.replace("hdr->pkt_size < hdr_size", "hdr->pkt_size < APR_HDR_SIZE")
    assert mutant != dispatch
    run_c("APR header longer than packet creates negative payload length",
          prefix + receive + mutant + main, assertion='response->payload_size == expected_size', cflags=flags)
    mutant = dispatch.replace("struct apr_resp_pkt resp = {};", "struct apr_resp_pkt resp;")
    assert mutant != dispatch
    run_c("APR original uninitialized pointer on zero payload",
          prefix + receive + mutant + main, assertion='response->payload == expected_payload', cflags=flags)


def afe_clock_errors():
    source = (ROOT / "sound/soc/qcom/qdsp6/q6afe.c").read_text()
    real = function(source, "q6afe_set_lpass_clock")
    shim = COMMON + r'''
#define AFE_API_VERSION_CLOCK_SET 1
#define AFE_PARAM_ID_CLOCK_SET 0x10290
#define AFE_MODULE_CLOCK_SET 0x1028f
#define dev_err(...) ((void)0)
struct device { struct device *parent; void *data; };
struct q6afe { unsigned int status; };
struct afe_clk_set { unsigned int clk_set_minor_version, clk_id, clk_freq_in_hz,
                     clk_attri, clk_root, enable; };
static struct afe_clk_set sent;
static int response, calls;
static void *dev_get_drvdata(struct device *dev) { return dev->data; }
static int q6afe_set_param(struct q6afe *afe, void *port, void *data,
                          int param_id, int module_id, int psize)
{
    assert(param_id == AFE_PARAM_ID_CLOCK_SET && module_id == AFE_MODULE_CLOCK_SET);
    assert(psize == sizeof(sent) && !port);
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
            assert(q6afe_set_lpass_clock(&dev, 0x30c, 1, 2, freq) == response);
            if (calls != 1 || sent.enable != enable || sent.clk_freq_in_hz != freq ||
                sent.clk_attri != 1 || sent.clk_root != 2 || sent.clk_id != 0x30c) return 2;
        }
    }
    return 0;
}
'''
    run_c("AFE clock enable/disable preserves DSP and transport errors", shim + real + main)
    mutant = real.replace("\treturn ret;", "\treturn ret == -EINVAL ? 0 : ret;")
    run_c("AFE unsupported status success exemption", shim + mutant + main, assertion='q6afe_set_lpass_clock(&dev, 0x30c, 1, 2, freq) == response')


def afe_mi2s_startup_errors():
    source=(ROOT/'sound/soc/qcom/sm8250.c').read_text()
    ports=['PRIMARY_MI2S_RX','SECONDARY_MI2S_RX','TERTIARY_MI2S_RX','QUINARY_MI2S_RX','LPI_MI2S_RX_0','LPI_MI2S_TX_3']
    clocks=['PRI','SEC','TER','QUI','INT0','INT3']
    defines='\n'.join(f'#define {p} {i+1}' for i,p in enumerate(ports))+'\n'
    defines+='\n'.join(f'#define Q6AFE_LPASS_CLK_ID_{p}_MI2S_IBIT {20+i}' for i,p in enumerate(clocks))+'\n'
    shim=COMMON+r'''
#define SND_SOC_DAIFMT_BP_FP 1
#define SND_SOC_DAIFMT_BC_FC 2
#define SND_SOC_DAIFMT_NB_NF 4
#define SND_SOC_DAIFMT_I2S 8
#define SNDRV_PCM_STREAM_PLAYBACK 0
#define SNDRV_PCM_STREAM_CAPTURE 1
#define MI2S_BCLK_RATE 1536000
#define AFE_PORT_MAX 256
struct snd_soc_dai { int id; };
struct sm8250_snd_data { bool stream_prepared[AFE_PORT_MAX]; unsigned int mi2s_clk_id[AFE_PORT_MAX]; };
struct snd_soc_pcm_runtime { struct snd_soc_dai *cpu, *codec; void *dev; struct sm8250_snd_data *card; };
struct snd_pcm_substream { struct snd_soc_pcm_runtime *rtd; int stream; };
struct snd_pcm_hw_params { int unused; };
#define snd_soc_substream_to_rtd(s) ((s)->rtd)
#define snd_soc_rtd_to_cpu(r,i) ((r)->cpu)
#define snd_soc_rtd_to_codec(r,i) ((r)->codec)
#define snd_soc_card_get_drvdata(c) (c)
#define for_each_rtd_codec_dais(r,i,d) for(i=0;i<2 && ((d)=&(r)->codec[i]);i++)
static int clk_on, fmt_calls, fmt_fail, enable_error, disable_error, disables, warnings, sdw_calls;
#define dev_err(...) (warnings++)
static int snd_soc_dai_set_sysclk(struct snd_soc_dai *d,int id,int rate,int dir)
{
 assert(id==d->id+19); assert(dir==(d->id==6));
 if(rate) { if(enable_error) return enable_error; assert(rate==MI2S_BCLK_RATE); clk_on=1; }
 else { disables++; if(disable_error) return disable_error; clk_on=0; }
 return 0;
}
static int snd_soc_dai_set_fmt(struct snd_soc_dai *d,unsigned int f)
{ return ++fmt_calls==fmt_fail ? -EREMOTEIO : 0; }
static int qcom_snd_sdw_startup(struct snd_pcm_substream *s) { sdw_calls++;return 0; }
static void qcom_snd_sdw_shutdown(struct snd_pcm_substream *s) { sdw_calls++; }
static int qcom_snd_sdw_hw_free(struct snd_pcm_substream *s,bool *prepared) { return 0; }
static void qcom_snd_usb_offload_jack_remove(struct snd_soc_pcm_runtime *rtd, bool *setup) { }
#define USB_RX 101
'''
    shim = shim.replace("unsigned int mi2s_clk_id[AFE_PORT_MAX];",
                        "unsigned int mi2s_clk_id[AFE_PORT_MAX]; bool usb_offload_jack_setup;")
    funcs=function(source,'sm8250_snd_hw_params')+function(source,'sm8250_snd_hw_free')
    if "static int sm8250_disable_bclk(" in source:
        funcs = function(source, "sm8250_disable_bclk") + funcs
    shutdown = re.search(r"\.shutdown = (\w+),", source).group(1)
    if shutdown != "qcom_snd_sdw_shutdown":
        funcs += function(source, shutdown)
    funcs += function(source, "sm8250_snd_exit")
    main=r'''
int main(void) {
 struct snd_soc_dai cpu,codec[2]={{0},{0}};
 struct sm8250_snd_data data={0};
 struct snd_soc_pcm_runtime rtd={.cpu=&cpu,.codec=codec,.card=&data};
 struct snd_pcm_substream sub={.rtd=&rtd};struct snd_pcm_hw_params params={0};
 int cases=0;
 for(cpu.id=1;cpu.id<=6;cpu.id++) {
  sub.stream=cpu.id==6;
  for(fmt_fail=1;fmt_fail<=3;fmt_fail++) {
   fmt_calls=disables=0; enable_error=disable_error=0;
   int ret=sm8250_snd_hw_params(&sub,&params);
   assert(ret==-EREMOTEIO && !clk_on && disables==1 && !data.mi2s_clk_id[cpu.id]);cases++;
  }
  fmt_calls=0;fmt_fail=0;enable_error=-ETIMEDOUT;disables=0;
  assert(sm8250_snd_hw_params(&sub,&params)==-ETIMEDOUT && !fmt_calls && !disables);
  enable_error=0; assert(!sm8250_snd_hw_params(&sub,&params) && clk_on);
  /* ASoC invokes machine hw_free if the subsequent codec hw_params fails. */
  assert(!sm8250_snd_hw_free(&sub) && !clk_on && !data.mi2s_clk_id[cpu.id]);
  int old_disables=disables; assert(!sm8250_snd_hw_free(&sub) && disables==old_disables);
 }
 cpu.id=1;sub.stream=0;fmt_calls=0;fmt_fail=2;disable_error=-EIO;warnings=0;
 assert(sm8250_snd_hw_params(&sub,&params)==-EREMOTEIO && clk_on && warnings==1 && data.mi2s_clk_id[1]);
 disable_error=0;SHUTDOWN(&sub);
 if (clk_on || data.mi2s_clk_id[1] || sdw_calls != 1) return 1;

 /* A new hw_params cannot start until it releases the old vote. */
 fmt_calls=0;fmt_fail=2;disable_error=-EIO;
 assert(sm8250_snd_hw_params(&sub,&params)==-EREMOTEIO && clk_on);
 fmt_calls=0;fmt_fail=0;
 if (sm8250_snd_hw_params(&sub,&params) != -EIO || fmt_calls) return 1;
 disable_error=0;assert(!sm8250_snd_hw_params(&sub,&params) && clk_on);

 /* A failed hw_free and close leave the vote for link exit. */
 disable_error=-EIO;
 assert(sm8250_snd_hw_free(&sub)==-EIO);
 SHUTDOWN(&sub);
 assert(clk_on && data.mi2s_clk_id[1]);
 disable_error=0;
 sm8250_snd_exit(&rtd);
 if (clk_on || data.mi2s_clk_id[1] || sdw_calls != 2) return 1;
 cpu.id=100;fmt_calls=0;assert(!sm8250_snd_hw_params(&sub,&params) && !fmt_calls);
 printf("%d CPU/codec set_fmt faults: errno preserved, BCLK rolled back; 6 clock enable faults propagated\n",cases);
 puts("6 downstream hw_params rollback + repeated hw_free: PASS; rollback error visible/original errno preserved: PASS");
 return 0;
}
'''
    main = main.replace("SHUTDOWN", shutdown)
    run_c('G14 machine hw_params/hw_free error unwind',shim+defines+funcs+main)
    mutant=funcs.replace('\t\tif (ret)\n\t\t\tgoto err_disable_bclk;', '\t\t(void)ret;')
    assert mutant != funcs
    run_c('G14 swallowed codec format error rejected',shim+defines+mutant+main,assertion='ret==-EREMOTEIO && !clk_on && disables==1 && !data.mi2s_clk_id[cpu.id]')
    assert '.hw_params = sm8250_snd_hw_params' in source
    core=(ROOT/'sound/soc/soc-pcm.c').read_text()
    assert 'soc_pcm_hw_clean(rtd, substream, 1)' in function(core,'__soc_pcm_hw_params')
    assert 'snd_soc_link_hw_free(substream, rollback)' in function(core,'soc_pcm_hw_clean')
    print('G14 production ops and ASoC downstream hw_params -> machine hw_free wiring: PASS')


def afe_service_readiness():
    core_source = (ROOT / "sound/soc/qcom/qdsp6/q6core.c").read_text()
    afe_source = (ROOT / "sound/soc/qcom/qdsp6/q6afe.c").read_text()
    structs = "\n".join(re.search(r"struct " + name + r" \{.*?\}(?: __packed)?;",
                                  core_source, re.S).group() for name in
                        ["avcs_svc_info", "avcs_cmdrsp_get_version", "avcs_svc_api_info",
                         "avcs_cmdrsp_get_fwk_version", "q6core"])
    definitions = "\n".join(re.findall(r"^#define (?:AVCS_\w+|\w*READY_TIMEOUT_MS)\s+.*$",
                                        core_source, re.M))
    definitions += "\n" + "\n".join(re.findall(r"^#define Q6_READY_(?:MIN|MAX)_DELAY_MS.*$",
                                                 core_source, re.M))
    refs = function(core_source, "q6core_get") + function(core_source, "q6core_put")
    callback = function(core_source, "q6core_callback")
    query = function(core_source, "q6core_query")
    ready = function(core_source, "q6core_is_adsp_ready")
    worker = ""
    if "q6core_check_ready(" in core_source:
        worker = function(core_source, "q6core_retry_consumer")
        worker += function(core_source, "q6core_check_ready")
    else:
        structs = structs.replace("struct q6core {", "struct q6core {\n"
                                  "    struct delayed_work ready_work;\n"
                                  "    unsigned int ready_delay_ms; bool ready;")
    probe = function(afe_source, "q6afe_probe")
    shim = COMMON + r'''
#define __packed __attribute__((packed))
#define GFP_ATOMIC 0
#define GFP_KERNEL 0
#define EPROBE_DEFER 517
#define ENOTSUPP 524
#define ADSP_EUNSUPPORTED 3
#define ADSP_EBUSY 12
#define ADSP_ENOTREADY 10
#define APR_SVC_AFE 4
#define APR_SVC_ASM 7
#define APR_SVC_ADM 8
#define APR_BASIC_RSP_RESULT 0x110e8
#define APR_MSG_TYPE_SEQ_CMD 0
#define APR_PKT_VER 0
#define APR_HDR_LEN(value) (value)
#define APR_HDR_FIELD(type, len, ver) (len)
#define msecs_to_jiffies(value) (value)
#define time_after_eq(left, right) ((long)((left) - (right)) >= 0)
#define READ_ONCE(x) (x)
#define WRITE_ONCE(x, v) ((x) = (v))
#define struct_size(ptr, member, count) (sizeof(*(ptr)) + sizeof((ptr)->member[0]) * (count))
#define dev_err(...) ((void)0)
#define dev_err_probe(dev, error, ...) (error)
#define dev_info(...) ((void)0)
#define min(a, b) ((a) < (b) ? (a) : (b))
#include <stddef.h>
#define container_of(p, t, m) ((t *)((char *)(p) - offsetof(t, m)))
struct work_struct { bool pending; unsigned int delay; void (*fn)(struct work_struct *); };
struct delayed_work { struct work_struct work; };
#define to_delayed_work(w) container_of(w, struct delayed_work, work)
static bool schedule_delayed_work(struct delayed_work *w, unsigned int delay)
{ assert(!w->work.pending); w->work.pending = true; w->work.delay = delay; return true; }
static void cancel_delayed_work_sync(struct delayed_work *w) { w->work.pending = false; }
static void dev_warn(void *dev, const char *fmt, ...) { }
typedef uint32_t u32;
typedef int wait_queue_head_t;
typedef struct { bool held; } spinlock_t;
#define spin_lock_irqsave(lock, flags) ((flags) = 0, assert(!(lock)->held), (lock)->held = true)
#define spin_unlock_irqrestore(lock, flags) ((void)(flags), assert((lock)->held), (lock)->held = false)
typedef int refcount_t;
struct completion { int done; };
static void refcount_inc(int *p) { ++*p; }
static bool refcount_dec_and_test(int *p) { return --*p == 0; }
static void complete(struct completion *c) { c->done++; }
static void init_completion(struct completion *c) { c->done = 0; }
static void wait_for_completion(struct completion *c) { assert(c->done == 1); }
static void refcount_set(int *refs, int count) { *refs = count; }
static void *kzalloc(size_t size, int flags) { return calloc(1, size); }
#define kfree free
static spinlock_t q6core_lock, q6afe_callback_lock;
static int q6core_token;
static int atomic_inc_return(int *token) { return ++*token; }
struct mutex { bool held; };
struct device { void *data, *of_node; struct device *parent; };
struct apr_device { struct device dev; unsigned int svc_id; };
#define to_apr_device(d) container_of(d, struct apr_device, dev)
static const int aprbus __attribute__((unused)) = 0;
static struct apr_device *devices[6];
static unsigned int retries[6];
static void driver_deferred_probe_trigger_device(struct device *dev)
{
    for (unsigned int i = 0; i < ARRAY_SIZE(devices); i++)
        if (devices[i] && dev == &devices[i]->dev) retries[i]++;
}
static int bus_for_each_dev(const int *bus, struct device *start, void *data,
                            int (*fn)(struct device *, void *))
{
    for (unsigned int i = 0; i < ARRAY_SIZE(devices); i++)
        if (devices[i]) assert(!fn(&devices[i]->dev, data));
    return 0;
}
struct apr_hdr { u32 hdr_field, pkt_size, src_port, dest_port, token, opcode; };
struct apr_pkt { struct apr_hdr hdr; };
struct apr_resp_pkt { struct apr_hdr hdr; void *payload; int payload_size; };
struct aprv2_ibasic_rsp_result_t { u32 opcode, status; };
#define APR_HDR_SIZE sizeof(struct apr_hdr)
static unsigned long jiffies;
static int mode, queries, callbacks, allocations, versions, populations;
static void mutex_lock(struct mutex *lock) { assert(!lock->held); lock->held = true; }
static void mutex_unlock(struct mutex *lock) { assert(lock->held); lock->held = false; }
static void wake_up(wait_queue_head_t *wait) { callbacks++; }
static void *dev_get_drvdata(struct device *dev) { return dev->data; }
static void *kmemdup(const void *data, size_t size, int flags)
{ void *copy = malloc(size); if (copy) memcpy(copy, data, size); return copy; }
static int apr_send_pkt(struct apr_device *apr, struct apr_pkt *pkt);
#define wait_event_timeout(wait, condition, timeout) do { (void)&(wait); (void)(timeout); (void)(condition); } while (0)
'''
    send = r'''
static int apr_send_pkt(struct apr_device *apr, struct apr_pkt *pkt)
{
    struct q6core *core = apr->dev.data;
    assert(core->lock.held && !core->completed && !core->avcs_state);
    assert(core->waiting && pkt->hdr.token == core->token && pkt->hdr.token);
    assert(!pkt->hdr.src_port && !pkt->hdr.dest_port);
    assert(pkt->hdr.opcode == AVCS_CMD_ADSP_EVENT_GET_STATE);
    queries++; jiffies += Q6_READY_TIMEOUT_MS;
    if (mode == 6) return -ENOTCONN;
    if (mode == 13) return -EBUSY;
    if (mode == 2 || (mode == 1 && queries < 4)) return 0;
    u32 state = mode == 3 ? 0 : 1;
    struct aprv2_ibasic_rsp_result_t basic = {
        .opcode = AVCS_CMD_ADSP_EVENT_GET_STATE,
        .status = mode == 4 ? ADSP_EUNSUPPORTED : mode == 5 ? 0x16 : 0
    };
    struct apr_resp_pkt response = {
        .hdr = { .opcode = AVCS_CMDRSP_ADSP_EVENT_GET_STATE, .token = pkt->hdr.token },
        .payload = &state, .payload_size = sizeof(state)
    };
    if (mode == 4 || mode == 5 || mode == 9 || mode == 10 || mode == 12) {
        response.hdr.opcode = APR_BASIC_RSP_RESULT;
        response.payload = &basic;
        response.payload_size = mode == 10 ? sizeof(basic) - 1 : sizeof(basic);
    }
    if (mode == 7) response.payload_size = sizeof(state) - 1;
    if (mode == 8) response.payload = NULL;
    if (mode == 11) response.hdr.token--;
    if (mode == 12) basic.opcode++;
    int result = q6core_callback(apr, &response);
    assert(result == ((mode == 7 || mode == 8 || mode == 10) ? -EPROTO : 0));
    return 0;
}
struct q6afe {
    int ainfo, wait, port_list, late_votes, vote_work, port_work;
    spinlock_t response_lock, port_list_lock;
    struct apr_device *apr; struct device *dev; struct mutex lock;
};
static void *devm_kzalloc(struct device *dev, size_t size, int flags)
{ allocations++; return calloc(1, size); }
static void q6core_get_svc_api_info(unsigned int id, int *info) { versions++; }
static void mutex_init(struct mutex *lock) { lock->held = false; }
static void spin_lock_init(spinlock_t *lock) { lock->held = false; }
static void init_waitqueue_head(int *wait) { *wait = 0; }
#define INIT_LIST_HEAD(head) (*(head) = 0)
static void afe_init_delayed_work(int *work, int fn) { *work = 0; }
static void core_init_delayed_work(struct delayed_work *work, void (*fn)(struct work_struct *))
{ work->work.fn = fn; }
#define INIT_DELAYED_WORK(w, fn) _Generic((w), \
    int *: afe_init_delayed_work, struct delayed_work *: core_init_delayed_work)(w, fn)
#define q6afe_reclaim_votes 0
#define q6afe_reclaim_ports 0
static void dev_set_drvdata(struct device *dev, void *data) { dev->data = data; }
static int of_platform_populate(void *node, void *matches, void *lookup, struct device *dev)
{ populations++; return 0; }
static void q6afe_remove(struct apr_device *adev) { }
struct q6asm {
    int ainfo, mem_wait;
    spinlock_t slock;
    struct device *dev; struct apr_device *adev;
};
struct q6adm {
    int ainfo, matrix_map_wait, copps_list;
    spinlock_t copps_list_lock;
    struct apr_device *apr; struct device *dev; struct mutex lock;
};
static int devm_of_platform_populate(struct device *dev)
{ populations++; return 0; }
'''
    main = r'''
static void run_ready_work(struct q6core *core)
{
    struct work_struct *work = &core->ready_work.work;

    assert(work->pending);
    jiffies += work->delay;
    work->pending = false;
    work->fn(work);
}

int main(void)
{
    static struct device parent, other_parent;
    struct apr_device afe_apr = { .dev.parent = &parent, .svc_id = APR_SVC_AFE };
    struct apr_device core_apr = { .dev.parent = &parent, .svc_id = 3 };
    struct apr_device asm_apr = { .dev.parent = &parent, .svc_id = APR_SVC_ASM };
    struct apr_device adm_apr = { .dev.parent = &parent, .svc_id = APR_SVC_ADM };
    struct apr_device other = { .dev.parent = &other_parent, .svc_id = APR_SVC_AFE };
    struct apr_device unrelated = { .dev.parent = &parent, .svc_id = 5 };

    assert(q6afe_probe(&afe_apr) == -EPROBE_DEFER);
    assert(!queries && !allocations && !versions && !populations);
    struct apr_device *siblings[] = { &afe_apr, &asm_apr, &adm_apr, &other, &unrelated, &core_apr };
    memcpy(devices, siblings, sizeof(devices));

    mode = 13;
    assert(!q6core_probe(&core_apr));
    struct q6core *core = core_apr.dev.data;
    if (!core->ready_work.work.pending)
        return 4;
    assert(q6afe_probe(&afe_apr) == -EPROBE_DEFER && !queries);
    run_ready_work(core); /* GLINK intent unavailable */
    if (!core->ready_work.work.pending || core->ready_work.work.delay != 100)
        return 5;
    mode = 3;
    for (int i = 0; i < 9; i++) {
        run_ready_work(core);
        assert(core->ready_work.work.pending && core->ready_work.work.delay <= 1000);
    }
    assert(jiffies > 3000 && !retries[0]);
    mode = 0;
    run_ready_work(core);
    assert(retries[0] == 1 && retries[1] == 1 && retries[2] == 1);
    assert(!retries[3] && !retries[4] && !retries[5]);
    u32 old_token = core->token;
    assert(!core->ready_work.work.pending && core->ready);
    assert(!q6afe_probe(&afe_apr));
    free(afe_apr.dev.data);
    q6core_exit(&core_apr);
    assert(!g_core && !core_apr.dev.data);
    assert(q6afe_probe(&afe_apr) == -EPROBE_DEFER);
    assert(!q6core_probe(&core_apr));
    core = core_apr.dev.data;
    assert(!core->ready && core->ready_work.work.pending);
    mode = 11; /* stale response, with the old generation's token */
    run_ready_work(core);
    assert(core->token != old_token && !core->ready && core->ready_work.work.pending);
    mode = 0;
    run_ready_work(core);
    assert(core->ready && retries[0] == 2 && retries[1] == 2 && retries[2] == 2);
    assert(!retries[3] && !retries[4] && !retries[5]);
    q6core_exit(&core_apr);
    assert(!g_core && !core_apr.dev.data);

    for (mode = 0; mode <= 12; mode++) {
        bool expected = mode == 0 || mode == 1 || mode == 4;
        queries = callbacks = allocations = versions = populations = 0; jiffies = 0;
        assert(!q6core_probe(&core_apr));
        core = core_apr.dev.data;
        core->avcs_state = 1; core->completed = true;
        for (int i = 0; i < 4 && core->ready_work.work.pending; i++)
            run_ready_work(core);
        int result = q6afe_probe(&afe_apr);
        if (result != (expected ? 0 : -EPROBE_DEFER)) return 1;
        if (allocations != expected || versions != expected || populations != expected) return 2;
        int expected_queries = (mode == 1 ? 4 :
            mode == 2 || mode == 3 || mode == 6 || mode == 9 || mode == 11 || mode == 12 ? 4 : 1);
        if (queries != expected_queries) return 3;
        assert(!core->lock.held && !core->waiting && core->users == 1);
        if (expected) free(afe_apr.dev.data);
        q6core_exit(&core_apr);
    }
    return 0;
}
'''
    lifecycle = function(core_source, "q6core_probe") + function(core_source, "q6core_exit")
    prefix = '\n'.join([shim, definitions, structs, 'static struct q6core *g_core;',
                        refs, callback, send, query, ready])
    suffix = worker + lifecycle
    run_c("AFE waits for token-matched AVCS static services before publishing clocks/DAIs",
          prefix + suffix + probe + main)
    mutant = re.sub(r'\n\tif \(!q6core_is_adsp_ready\(\w*\)\).*?;\n', '', probe, flags=re.S)
    assert mutant != probe
    run_c("AFE old PDR-UP-only startup races the unregistered DSP service",
          prefix + suffix + mutant + main, assertion='q6afe_probe(&afe_apr) == -EPROBE_DEFER')
    for name in ("q6asm", "q6adm"):
        peer_source = (ROOT / f"sound/soc/qcom/qdsp6/{name}.c").read_text()
        peer_probe = function(peer_source, name + "_probe")
        peer_main = main.replace("q6afe_probe", name + "_probe")
        peer_prefix = prefix.replace("static spinlock_t q6core_lock, q6afe_callback_lock;",
                                     "static spinlock_t q6core_lock;")
        run_c(name + " defers before allocation/version query on absent CORE, "
              "APR_ENOSERVICE, timeout and malformed readiness",
              peer_prefix + suffix + peer_probe + peer_main)
        peer_mutant = re.sub(r'\n\tif \(!q6core_is_adsp_ready\(\w*\)\).*?;\n',
                             '', peer_probe, flags=re.S)
        assert peer_mutant != peer_probe
        run_c(name + " missing readiness barrier queries an unregistered CORE",
              peer_prefix + suffix + peer_mutant + peer_main, assertion=f"{name}_probe(&afe_apr) == -EPROBE_DEFER")
    mutant = worker.replace('ret == -EOPNOTSUPP ||', 'ret == -ETIMEDOUT || ret == -EOPNOTSUPP ||')
    assert mutant != worker
    run_c("Q6CORE timeout is not evidence of unsupported readiness",
          prefix + mutant + lifecycle + probe + main, assertion='core->token != old_token && !core->ready && core->ready_work.work.pending')
    mutant = worker.replace("driver_deferred_probe_trigger_device(dev);", "(void)dev;")
    assert mutant != worker
    run_c("Q6CORE omitting the readiness event strands deferred consumers",
          prefix + mutant + lifecycle + probe + main, assertion='retries[0] == 1 && retries[1] == 1 && retries[2] == 1')
    mutant = callback.replace(' ||\n\t    hdr->token != core->token', '')
    assert mutant != callback
    run_c("Q6CORE rejects stale ready responses from an earlier transaction",
          prefix.replace(callback, mutant) + suffix + probe + main,
          assertion='core->token != old_token && !core->ready && core->ready_work.work.pending')
    return shim, definitions, structs, refs, callback, query


def core_version_diagnostics(parts):
    shim, definitions, structs, refs, callback, query = parts
    source = (ROOT / "sound/soc/qcom/qdsp6/q6core.c").read_text()
    api_header = (ROOT / "sound/soc/qcom/qdsp6/q6core.h").read_text()
    api_struct = re.search(r"struct q6core_svc_api_info \{.*?\};", api_header, re.S).group()
    get_info = function(source, "q6core_get_svc_api_info")
    shim = shim.replace("static void dev_warn(void *dev, const char *fmt, ...) { }",
                        "static void dev_warn(void *dev, const char *fmt, ...);")
    shim = shim.replace("#define dev_info(...) ((void)0)",
                        "static void dev_info(void *dev, const char *fmt, ...);")
    shim += '\n#include <stdarg.h>\n'
    shim = shim.replace("static spinlock_t q6core_lock, q6afe_callback_lock;",
                        "static spinlock_t q6core_lock;")
    shim = shim.replace("static unsigned long jiffies;", "")
    shim = shim.replace("static int mode, queries, callbacks, allocations, versions, populations;",
                        "static int mode, queries, callbacks;")
    # Preserve the real allocation failure path as well as protocol failures.
    shim = shim.replace("void *copy = malloc(size);", "void *copy = mode == 15 ? NULL : malloc(size);")
    transport = r'''
static unsigned int warnings;
static unsigned int version_reports;
static char diagnostic[512];
static void dev_info(void *dev, const char *fmt, ...)
{
    assert(dev == &g_core->adev->dev && !g_core->response_lock.held);
    version_reports++;
}
static u32 last_command, last_token, last_response;
static void dev_warn(void *dev, const char *fmt, ...)
{
    assert(dev == &g_core->adev->dev && !g_core->response_lock.held);
    va_list args; va_start(args, fmt);
    vsnprintf(diagnostic, sizeof(diagnostic), fmt, args); va_end(args);
    warnings++;
}
static int apr_send_pkt(struct apr_device *apr, struct apr_pkt *pkt)
{
    struct q6core *core = apr->dev.data;
    assert(core->lock.held && core->waiting && !core->completed);
    queries++; last_command = pkt->hdr.opcode; last_token = pkt->hdr.token;
    last_response = core->response_opcode;
    if (mode == 6) return 0; /* timeout */
    if (mode == 14) return -ENOTCONN;
    struct { struct avcs_cmdrsp_get_fwk_version hdr; struct avcs_svc_api_info svc; } fwk = {
        .hdr.num_services = 1, .svc = { 4, 0x1234, 0x5678 }
    };
    struct { struct avcs_cmdrsp_get_version hdr; struct avcs_svc_info svc; } old = {
        .hdr.num_services = 1, .svc = { 4, 0xabcd }
    };
    struct aprv2_ibasic_rsp_result_t basic = { pkt->hdr.opcode, 0 };
    struct apr_resp_pkt response = {
        .hdr = { .opcode = core->response_opcode, .token = pkt->hdr.token },
        .payload = &fwk, .payload_size = sizeof(fwk)
    };
    if (pkt->hdr.opcode == AVCS_GET_VERSIONS) {
        response.payload = &old; response.payload_size = sizeof(old);
    }
    switch (mode) {
    case 1: response.payload_size = -4; response.payload = (void *)1; break;
    case 2: response.payload_size = 0; response.payload = NULL; break;
    case 3: response.payload_size = sizeof(fwk.hdr) - 1; break;
    case 4: response.payload = NULL; break;
    case 5: fwk.hdr.num_services = UINT32_MAX; break;
    case 7: basic.status = 0x16; break;
    case 8: basic.status = ADSP_EUNSUPPORTED; break;
    case 9:
        if (pkt->hdr.opcode == AVCS_CMD_GET_FWK_VERSION)
            basic.status = ADSP_EUNSUPPORTED;
        break;
    case 10: response.hdr.token--; break;
    case 11: response.hdr.opcode++; break;
    case 12: basic.opcode++; basic.status = 0x16; break;
    case 13: break; /* successful basic ACK without dedicated version response */
    case 16: response.payload_size = sizeof(basic) - 1; break;
    case 17: response.payload_size = sizeof(fwk.hdr); fwk.hdr.num_services = 0; break;
    case 18: response.payload_size = -1; response.payload = (void *)1; break;
    }
    if (mode == 7 || mode == 8 || (mode == 9 && basic.status) ||
        mode == 12 || mode == 13 || mode == 16 || mode == 18) {
        response.hdr.opcode = APR_BASIC_RSP_RESULT; response.payload = &basic;
        if (mode != 16 && mode != 18) response.payload_size = sizeof(basic);
        if (mode == 18) response.payload = (void *)1;
    }
    unsigned int count = mode == 10 || mode == 11 || mode == 12 ? 3 : 1;
    for (unsigned int i = 0; i < count; i++) {
        int ret = q6core_callback(apr, &response);
        assert(ret == ((mode >= 1 && mode <= 5) || mode == 16 || mode == 18 ?
                       -EPROTO : mode == 15 ? -ENOMEM : 0));
        assert(!warnings); /* no per-packet diagnostics, including stale packets */
        if (mode == 10 || mode == 11 || mode == 12 || mode == 13)
            assert(!core->completed);
    }
    return 0;
}
'''
    main = r'''
int main(void)
{
    struct apr_device apr = {0};
    struct q6core core = { .adev = &apr, .users = 1 };
    apr.dev.data = &core; g_core = &core;
    int expected[] = { 0, -EPROTO, -EPROTO, -EPROTO, -EPROTO, -EPROTO,
                      -ETIMEDOUT, -EINVAL, -ENOTSUPP, 0, -ETIMEDOUT,
                      -ETIMEDOUT, -ETIMEDOUT, -ETIMEDOUT, -ENOTCONN,
                      -ENOMEM, -EPROTO, -ENOTSUPP, -EPROTO };
    for (mode = 0; mode < (int)ARRAY_SIZE(expected); mode++) {
        struct q6core_svc_api_info info = { 0 };
        free(core.fwk_version); free(core.svc_version);
        core.fwk_version = NULL; core.svc_version = NULL;
        core.is_version_requested = false;
        queries = callbacks = warnings = version_reports = 0; diagnostic[0] = 0;
        int ret = q6core_get_svc_api_info(4, &info);
        assert(ret == expected[mode]);
        bool unexpected = ret && ret != -ENOTSUPP;
        assert(version_reports == (mode == 0 ? 2U : mode == 17 ? 1U : 0U));
        assert(warnings == (unsigned int)unexpected);
        assert(queries == (mode == 8 || mode == 9 ? 2 : 1));
        assert(core.is_version_requested == !unexpected);
        if (unexpected) {
            char field[64];
            snprintf(field, sizeof(field), "command %#x", last_command);
            assert(strstr(diagnostic, field));
            snprintf(field, sizeof(field), "token %#x", last_token);
            assert(strstr(diagnostic, field));
            snprintf(field, sizeof(field), "response %#x", last_response);
            assert(strstr(diagnostic, field));
            snprintf(field, sizeof(field), "DSP status %#x", mode == 7 ? 0x16 : 0);
            assert(strstr(diagnostic, field));
            snprintf(field, sizeof(field), ": %d", ret);
            assert(strstr(diagnostic, field));
        } else {
            assert(!diagnostic[0]);
            int saved_queries = queries;
            assert(q6core_get_svc_api_info(4, &info) == ret);
            assert(queries == saved_queries && !warnings);
        }
        if (!ret) {
            assert(info.api_version == (mode == 9 ? 0xabcdU : 0x1234U));
            assert(info.api_branch_version == (mode == 9 ? 0U : 0x5678U));
            assert(q6core_get_svc_api_info(99, &info) == -ENOTSUPP && !warnings);
        }
        assert(!core.lock.held && !core.waiting && core.users == 1);
    }
    free(core.fwk_version); free(core.svc_version);
    return 0;
}
'''
    prefix = '\n'.join([shim, definitions, structs, api_struct,
                        'static struct q6core *g_core;', refs, callback, transport])
    run_c("Q6CORE version failures log one transaction; unsupported falls back without warnings",
          prefix + query + get_info + main, cflags=("-fsanitize=undefined", "-fno-sanitize-recover=all"))
    mutant = re.sub(r'\n\tif \(ret < 0 && ret != -EOPNOTSUPP.*?status, ret\);\n',
                    '\n\t(void)status;\n', query, flags=re.S)
    assert mutant != query
    run_c("Q6CORE original silent version transaction failure",
          prefix + mutant + get_info + main, assertion='warnings == (unsigned int)unexpected')
    mutant = callback.replace(' ||\n\t    hdr->token != core->token', '')
    assert mutant != callback
    run_c("Q6CORE stale version response must not complete the current query",
          prefix.replace(callback, mutant) + query + get_info + main, assertion='!core->completed')


def afe_vote_protocol():
    source = (ROOT / "sound/soc/qcom/qdsp6/q6afe.c").read_text()
    structs = "\n".join(re.search(r"struct " + name + r" \{.*?\} __packed;", source, re.S).group()
                        for name in ["afe_cmd_remote_lpass_core_hw_vote_request",
                                     "afe_cmd_rsp_remote_lpass_core_hw_vote_request",
                                     "afe_cmd_remote_lpass_core_hw_devote_request",
                                     "afe_port_cmd_device_stop"])
    callback = "".join(function(source, name) for name in (
        "q6afe_retryable_rejection", "q6afe_schedule_vote_retry", "q6afe_port_needs_stop",
        "q6afe_late_port_response", "q6afe_late_vote_response",
        "q6afe_complete_response", "q6afe_callback") if f"{name}(" in source)
    helper = function(source, "afe_apr_send_pkt")
    if "q6afe_is_release(" in source:
        structs += "\n" + "\n".join(re.search(
            rf"struct {name} \{{.*?\}}(?: __packed)?;", source, re.S).group()
            for name in ["afe_port_param_data_v2", "afe_svc_cmd_set_param",
                         "afe_port_cmd_set_param_v2", "afe_clk_set",
                         "afe_digital_clk_cfg", "afe_clk_cfg"])
        helper = function(source, "q6afe_is_release") + helper
    vote = function(source, "q6afe_vote_lpass_core_hw")
    unvote = function(source, "q6afe_unvote") + function(source, "q6afe_unvote_lpass_core_hw")
    shim = COMMON + r'''
#include <sys/mman.h>
#include <stddef.h>
#define READ_ONCE(x) (x)
#define WRITE_ONCE(x, v) ((x) = (v))
#include <unistd.h>
typedef uint32_t u32;
typedef uint16_t u16;
#define AFE_PORT_MAX 256
#define __packed __attribute__((packed))
#define dev_err(...) ((void)0)
#define dev_dbg(...) ((void)0)
#define GFP_KERNEL 0
#define TIMEOUT_MS 3000
#define AFE_CLK_TOKEN 1024
#define ADSP_EBUSY 12
#define ADSP_ENOTREADY 10
#define APR_BASIC_RSP_RESULT 0x110e8
#define AFE_PORT_CMD_SET_PARAM_V2 0x100ef
#define AFE_PORT_CMD_DEVICE_STOP 0x100e6
#define AFE_PORT_CMD_DEVICE_START 0x100e5
#define AFE_SVC_CMD_SET_PARAM 0x100f3
#define AFE_PARAM_ID_CLOCK_SET 0x10200
#define AFE_PARAM_ID_LPAIF_CLK_CONFIG 0x10201
#define AFE_PARAM_ID_INT_DIGITAL_CDC_CLK_CONFIG 0x10202
#define AFE_CMD_REMOTE_LPASS_CORE_HW_VOTE_REQUEST 0x100f4
#define AFE_CMD_RSP_REMOTE_LPASS_CORE_HW_VOTE_REQUEST 0x100f5
#define AFE_CMD_REMOTE_LPASS_CORE_HW_DEVOTE_REQUEST 0x100f6
#define APR_MSG_TYPE_SEQ_CMD 0
#define APR_PKT_VER 0
#define APR_HDR_LEN(n) (n)
#define APR_HDR_FIELD(type, len, ver) (len)
#define msecs_to_jiffies(n) (n)
static unsigned long jiffies;
#define time_after_eq(a, b) ((long)((a) - (b)) >= 0)
#define wait_event_timeout(wait, condition, timeout) ((void)&(wait), (void)(timeout), (condition) ? 1 : 0)
static void free_local(void *ptr) { free(*(void **)ptr); }
#define __free(fn) __attribute__((cleanup(free_local)))
typedef int wait_queue_head_t;
struct mutex { bool held; };
typedef struct { bool held; } spinlock_t;
#define spin_lock_irqsave(lock, flags) ((flags) = 0, assert(!(lock)->held), (lock)->held = true)
#define spin_unlock_irqrestore(lock, flags) ((void)(flags), assert((lock)->held), (lock)->held = false)
struct aprv2_ibasic_rsp_result_t { u32 opcode, status; };
struct device { struct device *parent; void *data; };
struct apr_device { struct device dev; };
struct apr_hdr { u32 hdr_field, pkt_size, src_port, dest_port, token, opcode; };
struct apr_pkt { struct apr_hdr hdr; unsigned char payload[]; };
struct apr_resp_pkt { struct apr_hdr hdr; const void *payload; int payload_size; };
#define APR_HDR_SIZE sizeof(struct apr_hdr)
struct list_head { struct list_head *next, *prev; };
#define container_of(p, t, m) ((t *)((char *)(p) - offsetof(t, m)))
#define INIT_LIST_HEAD(head) ((head)->next = (head)->prev = (head))
#define list_for_each_entry(pos, head, member) \
    for (pos = container_of((head)->next, __typeof__(*pos), member); \
         &(pos)->member != (head); pos = container_of(pos->member.next, __typeof__(*pos), member))
static bool list_empty(struct list_head *head) { return head->next == head; }
static void list_del(struct list_head *node)
{ node->next->prev = node->prev; node->prev->next = node->next; }
static void list_add_tail(struct list_head *node, struct list_head *head)
{ node->prev = head->prev; node->next = head; head->prev->next = node; head->prev = node; }
static void list_move_tail(struct list_head *node, struct list_head *head)
{ list_del(node); list_add_tail(node, head); }
struct work_struct { int queued; };
struct delayed_work { struct work_struct work; };
#define to_delayed_work(w) container_of(w, struct delayed_work, work)
#define system_wq NULL
#define min(a,b) ((a) < (b) ? (a) : (b))
static unsigned int retry_delay;
static bool mod_delayed_work(void *queue, struct delayed_work *w, unsigned int delay)
{ w->work.queued++; retry_delay = delay; return true; }
struct q6afe_late_vote {
    struct list_head node; u32 token, hw_block_id, client_handle; bool owned, busy, released, attempted; unsigned int retry_ms;
};
static spinlock_t q6afe_callback_lock;
static u32 q6afe_token = AFE_CLK_TOKEN;
static u32 atomic_inc_return(u32 *p) { return ++*p; }
struct q6afe {
    struct apr_device *apr;
    struct device *dev;
    struct mutex lock;
    spinlock_t response_lock;
    struct q6afe_port *active_port;
    u32 token, command_opcode, response_opcode;
    bool waiting, completed, stopping, closing;
    unsigned long close_deadline;
    struct list_head late_votes;
    struct delayed_work vote_work, port_work;
    struct list_head port_list;
    spinlock_t port_list_lock;
    struct aprv2_ibasic_rsp_result_t result;
    u32 vote_handle;
    wait_queue_head_t wait;
};
struct q6afe_port {
    struct aprv2_ibasic_rsp_result_t result; wait_queue_head_t wait; int refcount;
    struct list_head node; struct q6afe *afe; int token, id;
    u32 recovery_token, recovery_opcode, recovery_status;
    bool recovery_pending, recovery_ready, recovery_busy;
    unsigned int retry_ms;
};
#define spin_lock(lock) assert(!(lock)->held); (lock)->held = true
#define spin_unlock(lock) assert((lock)->held); (lock)->held = false
static int wakes, mode, sends, callback_ret, allocation_error;
static bool remote_started;
static int stops;
static int remote_votes;
static u32 next_handle;
static unsigned char *guard_payload;
static void *dev_get_drvdata(struct device *dev) { return dev->data; }
static void mutex_lock(struct mutex *m) { assert(!m->held); m->held = true; }
static void mutex_unlock(struct mutex *m) { assert(m->held); m->held = false; }
static void wake_up(wait_queue_head_t *wait) { wakes++; }
static struct q6afe_port *q6afe_find_port(struct q6afe *afe, unsigned int token) { return NULL; }
static void q6afe_port_free(void *ref) { }
static void kref_put(int *ref, void (*fn)(void *)) { (*ref)--; }
static void kref_get(int *ref) { (*ref)++; }
static void *kzalloc(size_t size, int flags) { return allocation_error ? NULL : calloc(1, size); }
static void kfree(void *p) { free(p); }
#define kzalloc_obj(object) kzalloc(sizeof(object), GFP_KERNEL)
/* Test scenarios below represent independent DSP service generations. */
static void clear_late_votes(struct q6afe *afe)
{
    while (!list_empty(&afe->late_votes)) {
        struct q6afe_late_vote *vote = container_of(afe->late_votes.next, struct q6afe_late_vote, node);
        list_del(&vote->node); free(vote);
    }
}
static int strscpy(char *dst, const char *src, size_t len)
{ size_t n = strlen(src); snprintf(dst, len, "%s", src); return n < len ? (int)n : -E2BIG; }
static int apr_send_pkt(struct apr_device *apr, struct apr_pkt *pkt);
'''
    send = r'''
static int apr_send_pkt(struct apr_device *apr, struct apr_pkt *pkt)
{
    struct q6afe *afe = dev_get_drvdata(&apr->dev);
    struct apr_resp_pkt response = { .hdr.token = pkt->hdr.token };
    struct aprv2_ibasic_rsp_result_t basic = { .opcode = pkt->hdr.opcode };
    u32 handle = mode == 6 ? 0 : mode >= 20 ? ++next_handle : 0x55aa;
    sends++; assert(afe->lock.held);
    if (pkt->hdr.opcode == AFE_PORT_CMD_DEVICE_START) {
        if (mode == 35) return -EAGAIN;
        remote_started = true;
        return 0; /* DSP starts; response is deliberately withheld. */
    }
    if (pkt->hdr.opcode == AFE_PORT_CMD_DEVICE_STOP) {
        stops++;
        if (mode == 31) return -EAGAIN;
        if (mode != 33 && mode != 36) remote_started = false;
        if (mode == 32) return 0;
        basic.status = mode == 33 ? 3 : mode == 36 ? ADSP_ENOTREADY : 0;
        response.hdr.opcode = APR_BASIC_RSP_RESULT;
        response.payload = &basic; response.payload_size = sizeof(basic);
        return q6afe_callback(apr, &response);
    }
    if (mode == 5) return -ENOTCONN;
    if (pkt->hdr.opcode == AFE_CMD_REMOTE_LPASS_CORE_HW_DEVOTE_REQUEST) {
        if (mode == 11 || mode == 21) return -EAGAIN;
        if (mode == 12) return 0;
        if (mode >= 20 && mode != 23 && mode != 24) remote_votes--;
        if (mode == 22) return 0;
        basic.status = mode == 13 || mode == 23 ? 3 : mode == 24 ? ADSP_EBUSY : 0;
        response.hdr.opcode = APR_BASIC_RSP_RESULT;
        response.payload = &basic; response.payload_size = sizeof(basic);
        callback_ret = q6afe_callback(apr, &response);
        return 0;
    }
    assert(pkt->hdr.opcode == AFE_CMD_REMOTE_LPASS_CORE_HW_VOTE_REQUEST);
    assert(pkt->hdr.token > AFE_CLK_TOKEN);
    const struct afe_cmd_remote_lpass_core_hw_vote_request *request = (void *)pkt + APR_HDR_SIZE;
    assert(request->hw_block_id == 2 && !strcmp(request->client_name, "client"));
    if (mode == 1 || mode == 2 || mode == 3 || mode == 7 || mode == 9) {
        basic.status = mode == 9 ? 0x16 : mode == 1 ? 3 : 0;
        response.hdr.opcode = APR_BASIC_RSP_RESULT;
        response.payload = &basic;
        response.payload_size = mode == 7 ? 7 : sizeof(basic);
        callback_ret = q6afe_callback(apr, &response);
        if (mode != 2) return 0;
        assert(!afe->result.opcode && !wakes); /* ack alone has no handle */
    }
    if (mode == 8) return 0;
    if (mode >= 20) remote_votes++;
    response.hdr.opcode = AFE_CMD_RSP_REMOTE_LPASS_CORE_HW_VOTE_REQUEST;
    response.payload = guard_payload;
    memcpy(guard_payload, &handle, sizeof(handle));
    response.payload_size = mode == 4 ? 3 : sizeof(handle);
    callback_ret = q6afe_callback(apr, &response);
    return 0;
}
'''
    # rpmsg_trysend does not invoke the RX callback inline. Deliver queued
    # replies after the submitting CPU drops response_lock, as an IRQ would.
    original_shim = shim
    shim = shim.replace('#define spin_unlock_irqrestore(lock, flags) ((void)(flags), assert((lock)->held), (lock)->held = false)',
                        'static void deliver_responses(void);\n#define spin_unlock_irqrestore(lock, flags) do { (void)(flags); assert((lock)->held); (lock)->held = false; deliver_responses(); } while (0)')
    shim += r'''
static int q6afe_callback(struct apr_device *, const struct apr_resp_pkt *);
struct queued_response { struct apr_device *apr; struct apr_resp_pkt reply; unsigned char payload[8]; };
static struct queued_response pending_responses[4];
static unsigned response_count;
static bool delivering;
static int supply_response(struct apr_device *apr, const struct apr_resp_pkt *reply)
{
    struct q6afe *afe = dev_get_drvdata(&apr->dev);
    if (!afe->response_lock.held) return q6afe_callback(apr, reply);
    assert(response_count < ARRAY_SIZE(pending_responses));
    struct queued_response *q = &pending_responses[response_count++];
    q->apr = apr; q->reply = *reply;
    assert(reply->payload_size >= 0 && (unsigned)reply->payload_size <= sizeof(q->payload));
    memcpy(q->payload, reply->payload, reply->payload_size);
    return 0;
}
static void deliver_responses(void)
{
    if (delivering) return;
    delivering = true;
    while (response_count) {
        struct queued_response q = pending_responses[0];
        memmove(pending_responses, pending_responses + 1, --response_count * sizeof(q));
        q.reply.payload = q.payload;
        callback_ret = q6afe_callback(q.apr, &q.reply);
    }
    delivering = false;
}
'''
    send = send.replace('q6afe_callback(apr, &response)', 'supply_response(apr, &response)')
    main = r'''
int main(void)
{
    long page = sysconf(_SC_PAGESIZE);
    unsigned char *area = mmap(NULL, page * 2, PROT_READ | PROT_WRITE,
                              MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    assert(area != MAP_FAILED && !mprotect(area + page, page, PROT_NONE));
    guard_payload = area + page - sizeof(u32);
    struct apr_device apr = {0};
    struct q6afe afe = { .apr = &apr, .dev = &apr.dev };
    struct device child = { .parent = &apr.dev };
    apr.dev.data = &afe; INIT_LIST_HEAD(&afe.late_votes); INIT_LIST_HEAD(&afe.port_list);
    int errors[] = { 0, -EINVAL, 0, -ETIMEDOUT, -ETIMEDOUT,
                     -ENOTCONN, -EPROTO, -ETIMEDOUT, -ETIMEDOUT, -EINVAL };
    for (mode = 0; mode < (int)ARRAY_SIZE(errors); mode++) {
        clear_late_votes(&afe);
        u32 handle = 0xdeadbeef;
        wakes = sends = callback_ret = 0;
        int ret = q6afe_vote_lpass_core_hw(&child, 2, "client", &handle);
        assert(ret == errors[mode] && sends == 1 && !afe.lock.held);
        if (handle != (ret ? 0U : 0x55aaU)) return 2;
        if ((mode == 4 || mode == 7) && callback_ret != -EPROTO) return 3;
    }
    /* An unresolved timed-out vote blocks further resource acquisition. */
    mode = 8; clear_late_votes(&afe);
    u32 pending_handle = 1;
    assert(q6afe_vote_lpass_core_hw(&child, 2, "client", &pending_handle) == -ETIMEDOUT);
    assert(!pending_handle && !list_empty(&afe.late_votes));
    int old_sends = sends;
    assert(q6afe_vote_lpass_core_hw(&child, 2, "client", &pending_handle) == -EAGAIN);
    assert(sends == old_sends);
    struct q6afe_late_vote *late = container_of(afe.late_votes.next, struct q6afe_late_vote, node);
    struct aprv2_ibasic_rsp_result_t failed = { AFE_CMD_REMOTE_LPASS_CORE_HW_VOTE_REQUEST, 3 };
    struct apr_resp_pkt late_response = { .hdr = { .token = late->token, .opcode = APR_BASIC_RSP_RESULT },
                                        .payload = &failed, .payload_size = sizeof(failed) };
    assert(!q6afe_callback(&apr, &late_response) && list_empty(&afe.late_votes));
    /* A late successful vote keeps the resource handle for the reclaim worker. */
    assert(q6afe_vote_lpass_core_hw(&child, 2, "client", &pending_handle) == -ETIMEDOUT);
    late = container_of(afe.late_votes.next, struct q6afe_late_vote, node);
    u32 late_handle = 0x77;
    late_response.hdr.token = late->token;
    late_response.hdr.opcode = AFE_CMD_RSP_REMOTE_LPASS_CORE_HW_VOTE_REQUEST;
    late_response.payload = &late_handle; late_response.payload_size = sizeof(late_handle);
    assert(!q6afe_callback(&apr, &late_response));
    assert(late->client_handle == late_handle && afe.vote_work.work.queued == 1);
    clear_late_votes(&afe);
    /* All incomplete payload lengths are rejected before dereferencing. */
    struct apr_resp_pkt response = { .hdr.opcode = APR_BASIC_RSP_RESULT };
    for (unsigned int size = 0; size < 8; size++) {
        response.payload_size = size; response.payload = area + page - size;
        if (q6afe_callback(&apr, &response) != -EPROTO) return 4;
    }
    response.hdr.opcode = AFE_CMD_RSP_REMOTE_LPASS_CORE_HW_VOTE_REQUEST;
    for (unsigned int size = 0; size < 4; size++) {
        response.payload_size = size; response.payload = area + page - size;
        if (q6afe_callback(&apr, &response) != -EPROTO) return 5;
    }
    response.payload = NULL; response.payload_size = 4;
    if (q6afe_callback(&apr, &response) != -EPROTO) return 6;
    /* Signed lengths must be rejected before touching an inaccessible payload. */
    int lengths[] = { -1, -4, INT32_MIN, 0, 3 };
    u32 opcodes[] = { APR_BASIC_RSP_RESULT, AFE_CMD_RSP_REMOTE_LPASS_CORE_HW_VOTE_REQUEST };
    for (unsigned int op = 0; op < ARRAY_SIZE(opcodes); op++) {
        response.hdr.opcode = opcodes[op];
        for (unsigned int n = 0; n < ARRAY_SIZE(lengths); n++) {
            response.payload_size = lengths[n]; response.payload = area + page;
            assert(q6afe_callback(&apr, &response) == -EPROTO);
        }
        response.payload_size = 8; response.payload = NULL;
        assert(q6afe_callback(&apr, &response) == -EPROTO);
    }
    u32 handle = 1;
    allocation_error = 1;
    if (q6afe_vote_lpass_core_hw(&child, 2, "client", &handle) != -ENOMEM || handle) return 7;
    if (q6afe_vote_lpass_core_hw(&child, 2, "client", NULL) != -EINVAL) return 8;
    if (q6afe_vote_lpass_core_hw(&child, 2, NULL, &handle) != -EINVAL) return 9;
    assert(!munmap(area, page * 2));
    return 0;
}
'''
    body = shim + structs + callback + send + helper + vote + main
    run_c("AFE four-byte vote response, output handle, short/basic/transport errors", body)
    mutant = callback.replace("vote_rsp->client_handle",
                              "((const struct aprv2_ibasic_rsp_result_t *)data->payload)->status")
    run_c("AFE original eight-byte read of four-byte response",
          shim + structs + mutant + send + helper + vote + main, assertion='ret == errors[mode] && sends == 1 && !afe.lock.held')
    mutant = vote.replace("\treturn ret;", "\treturn ret == -EINVAL ? 0 : ret;")
    run_c("AFE blanket vote rejection suppression",
          shim + structs + callback + send + helper + mutant + main, assertion='ret == errors[mode] && sends == 1 && !afe.lock.held')
    # Isolate the pointer field on an unreadable page, while opcode and signed
    # length remain readable. This detects even evaluating data->payload early.
    order_shim = original_shim.replace(
        "struct apr_resp_pkt { struct apr_hdr hdr; const void *payload; int payload_size; };",
        "struct apr_resp_pkt { struct apr_hdr hdr; char pad1[4096 - sizeof(struct apr_hdr)]; "
        "const void *payload; char pad2[4096 - sizeof(void *)]; int payload_size; };")
    order_shim = order_shim.replace("static unsigned char *guard_payload;", "")
    order_shim = order_shim.replace("static int remote_votes;", "").replace("static u32 next_handle;", "")
    order_shim = order_shim.replace("static bool remote_started;", "").replace("static int stops;", "")
    order_shim = order_shim.replace("static unsigned long jiffies;", "")
    order_shim = order_shim.replace("static u32 q6afe_token = AFE_CLK_TOKEN;", "")
    order_shim = order_shim.replace("static int wakes, mode, sends, callback_ret, allocation_error;",
                                    "static int wakes, allocation_error;")
    order_main = r'''
int main(void)
{
    assert(sysconf(_SC_PAGESIZE) == 4096);
    struct apr_device apr = {0}; struct q6afe afe = {0}; apr.dev.data = &afe;
    struct apr_resp_pkt *data = mmap(NULL, sizeof(*data), PROT_READ | PROT_WRITE,
                                    MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    assert(data != MAP_FAILED);
    assert(!mprotect((char *)data + 4096, 4096, PROT_NONE));
    u32 opcodes[] = { APR_BASIC_RSP_RESULT, AFE_CMD_RSP_REMOTE_LPASS_CORE_HW_VOTE_REQUEST };
    int sizes[] = { -1, -4, INT32_MIN, 0, 3 };
    for (unsigned int op = 0; op < ARRAY_SIZE(opcodes); op++) {
        data->hdr.opcode = opcodes[op];
        for (unsigned int i = 0; i < ARRAY_SIZE(sizes); i++) {
            data->payload_size = sizes[i];
            fputs("AFE payload access guard\n", stderr);
            assert(q6afe_callback(&apr, data) == -EPROTO);
        }
    }
    assert(!wakes);
    assert(!munmap(data, sizeof(*data)));
    return 0;
}
'''
    order_body = order_shim + structs + callback + order_main
    run_c("AFE rejects signed short lengths before evaluating the payload pointer", order_body)
    mutant = callback.replace("(int)sizeof", "sizeof")
    assert mutant != callback
    run_c("AFE unsigned size comparison admits negative lengths",
          order_shim + structs + mutant + order_main, status=-signal.SIGSEGV, marker='AFE payload access guard')
    mutant = re.sub(r"data->payload_size < \(int\)sizeof\((\*\w+)\) \|\| !data->payload",
                    r"!data->payload || data->payload_size < (int)sizeof(\1)", callback)
    assert mutant != callback
    run_c("AFE payload pointer evaluated before length rejection",
          order_shim + structs + mutant + order_main, status=-signal.SIGSEGV, marker='AFE payload access guard')
    worker = function(source, "q6afe_reclaim_votes")
    reclaim_main = r'''
int main(void)
{
    struct apr_device apr = {0};
    struct q6afe afe = { .apr = &apr, .dev = &apr.dev };
    apr.dev.data = &afe;
    for (int fault = 10; fault <= 13; fault++) {
        INIT_LIST_HEAD(&afe.late_votes);
        struct q6afe_late_vote *pending = calloc(1, sizeof(*pending));
        pending->hw_block_id = 2; pending->client_handle = 0x77;
        list_add_tail(&pending->node, &afe.late_votes);
        mode = fault; allocation_error = fault == 10; sends = retry_delay = 0;
        q6afe_reclaim_votes(&afe.vote_work.work);
        assert(!list_empty(&afe.late_votes));
        if (fault <= 11) {
            assert(!pending->attempted && retry_delay == 100);
            q6afe_reclaim_votes(&afe.vote_work.work);
            assert(!pending->attempted && retry_delay == 200);
            mode = 0; allocation_error = 0;
            q6afe_reclaim_votes(&afe.vote_work.work);
            assert(list_empty(&afe.late_votes));
        } else {
            assert(pending->attempted && sends == 1 && !retry_delay);
            mode = 0;
            q6afe_reclaim_votes(&afe.vote_work.work);
            assert(sends == 1); /* Submitted/unknown or rejected: no blind retry. */
            clear_late_votes(&afe);
        }
    }
    return 0;
}
'''
    run_c("AFE reclaim retries only unsent ENOMEM/EAGAIN with backoff; no duplicate unvote",
          shim + structs + callback + send + helper + vote + unvote + worker + reclaim_main)
    owner_main = r'''
int main(void)
{
    struct apr_device apr = {0};
    struct q6afe afe = { .apr = &apr, .dev = &apr.dev };
    struct device child = { .parent = &apr.dev };
    static unsigned char payload[4]; guard_payload = payload;
    apr.dev.data = &afe; INIT_LIST_HEAD(&afe.late_votes); INIT_LIST_HEAD(&afe.port_list);
    for (int fault = 21; fault <= 24; fault++) {
        mode = 20; remote_votes = 0;
        u32 handle;
        assert(!q6afe_vote_lpass_core_hw(&child, 2, "client", &handle));
        assert(remote_votes == 1 && !list_empty(&afe.late_votes));
        mode = fault;
        int expected = fault == 21 || fault == 24 ? -EAGAIN : fault == 22 ? -ETIMEDOUT : -EINVAL;
        if (q6afe_unvote_lpass_core_hw(&child, 2, handle) != expected)
            return 1;
        int old_sends = sends;
        u32 replacement;
        assert(q6afe_vote_lpass_core_hw(&child, 2, "client", &replacement) == -EAGAIN);
        assert(sends == old_sends && !replacement);
        struct q6afe_late_vote *pending = container_of(afe.late_votes.next, struct q6afe_late_vote, node);
        assert(pending->client_handle == handle && !pending->owned && !pending->busy);
        mode = 20;
        if (fault == 21 || fault == 24) {
            q6afe_reclaim_votes(&afe.vote_work.work);
            assert(!remote_votes && list_empty(&afe.late_votes));
        } else if (fault == 22) {
            q6afe_reclaim_votes(&afe.vote_work.work);
            assert(sends == old_sends && !remote_votes); /* No duplicate devote. */
            struct aprv2_ibasic_rsp_result_t basic = { AFE_CMD_REMOTE_LPASS_CORE_HW_DEVOTE_REQUEST, 0 };
            struct apr_resp_pkt rsp = { .hdr = { .opcode = APR_BASIC_RSP_RESULT, .token = pending->token },
                                       .payload = &basic, .payload_size = sizeof(basic) };
            assert(!q6afe_callback(&apr, &rsp));
            q6afe_reclaim_votes(&afe.vote_work.work);
            assert(list_empty(&afe.late_votes) && sends == old_sends);
        } else {
            q6afe_reclaim_votes(&afe.vote_work.work);
            assert(sends == old_sends && remote_votes == 1);
            clear_late_votes(&afe); /* A service restart invalidates this resource. */
            continue;
        }
        assert(!q6afe_vote_lpass_core_hw(&child, 2, "client", &replacement));
        assert(replacement != handle && remote_votes == 1);
        assert(!q6afe_unvote_lpass_core_hw(&child, 2, replacement));
        assert(!remote_votes && list_empty(&afe.late_votes));
    }
    mode = 20;
    u32 handle;
    assert(!q6afe_vote_lpass_core_hw(&child, 2, "client", &handle));
    mode = 12; /* Sent, DSP has yet to respond or release the vote. */
    assert(q6afe_unvote_lpass_core_hw(&child, 2, handle) == -ETIMEDOUT);
    struct q6afe_late_vote *pending = container_of(afe.late_votes.next, struct q6afe_late_vote, node);
    struct aprv2_ibasic_rsp_result_t basic = { AFE_CMD_REMOTE_LPASS_CORE_HW_DEVOTE_REQUEST, ADSP_EBUSY };
    struct apr_resp_pkt rsp = { .hdr = { .opcode = APR_BASIC_RSP_RESULT, .token = pending->token },
                               .payload = &basic, .payload_size = sizeof(basic) };
    assert(!q6afe_callback(&apr, &rsp) && retry_delay == 100);
    int queued = afe.vote_work.work.queued;
    assert(!q6afe_callback(&apr, &rsp) && afe.vote_work.work.queued == queued);
    mode = 20;
    q6afe_reclaim_votes(&afe.vote_work.work);
    assert(!remote_votes && list_empty(&afe.late_votes));
    assert(!q6afe_callback(&apr, &rsp) && afe.vote_work.work.queued == queued);
    assert(!q6afe_vote_lpass_core_hw(&child, 2, "client", &handle));
    afe.closing = true;
    afe.close_deadline = jiffies + 1;
    assert(q6afe_vote_lpass_core_hw(&child, 2, "client", &(u32){0}) == -ENODEV);
    assert(!q6afe_unvote_lpass_core_hw(&child, 2, handle) && !remote_votes);
    struct q6afe_port port = { .afe = &afe, .refcount = 1, .token = 1, .id = 1 };
    INIT_LIST_HEAD(&afe.port_list);
    list_add_tail(&port.node, &afe.port_list);
    struct apr_pkt start = { .hdr.opcode = AFE_PORT_CMD_DEVICE_START };
    assert(afe_apr_send_pkt(&afe, &start, &port, start.hdr.opcode, NULL, NULL) == -ENODEV);
    mode = 34;
    remote_started = true;
    assert(!q6afe_port_stop(&port) && !remote_started);
    jiffies = afe.close_deadline;
    int old_sends = sends;
    assert(q6afe_port_stop(&port) == -ENODEV && sends == old_sends);
    return 0;
}
'''
    port_funcs = function(source, "q6afe_port_put") + function(source, "q6afe_port_stop") + function(source, "q6afe_reclaim_ports")
    run_c("AFE unvote recovery and closing permits only bounded release requests",
          shim + structs + callback + send + helper + vote + unvote + worker + port_funcs + owner_main)
    port_main = r'''
static void late_port_ack(struct apr_device *apr, struct q6afe_port *port, u32 status)
{
    struct aprv2_ibasic_rsp_result_t basic = { port->recovery_opcode, status };
    struct apr_resp_pkt rsp = { .hdr = { .opcode = APR_BASIC_RSP_RESULT, .token = port->recovery_token },
                               .payload = &basic, .payload_size = sizeof(basic) };
    assert(!q6afe_callback(apr, &rsp));
}
int main(void)
{
    struct apr_device apr = {0};
    struct q6afe afe = { .apr = &apr, .dev = &apr.dev };
    apr.dev.data = &afe; INIT_LIST_HEAD(&afe.late_votes);
    for (int fault = 0; fault <= 6; fault++) {
        INIT_LIST_HEAD(&afe.port_list);
        struct q6afe_port port = { .afe = &afe, .refcount = 1, .token = 1, .id = 1 };
        list_add_tail(&port.node, &afe.port_list);
        mode = 30; stops = 0; remote_started = false;
        struct apr_pkt start = { .hdr.opcode = AFE_PORT_CMD_DEVICE_START };
        assert(afe_apr_send_pkt(&afe, &start, &port, start.hdr.opcode, NULL, NULL) == -ETIMEDOUT);
        assert(remote_started && port.recovery_pending && !port.recovery_ready && port.refcount == 2);
        q6afe_port_put(&port); /* DAI unbind drops its original reference. */
        q6afe_reclaim_ports(&afe.port_work.work);
        assert(port.refcount == 1 && !stops); /* Lost ACK: retain, never guess STOP idempotence. */
        assert(afe_apr_send_pkt(&afe, &start, &port, start.hdr.opcode, NULL, NULL) == -EAGAIN);
        if (fault == 4) remote_started = false; /* Late START rejection. */
        late_port_ack(&apr, &port, fault == 4 ? 3 : 0);
        mode = fault == 1 ? 31 : fault == 2 ? 32 : fault == 3 ? 33 : fault == 6 ? 36 : 34;
        allocation_error = fault == 5;
        q6afe_reclaim_ports(&afe.port_work.work);
        allocation_error = 0;
        if (fault == 1 || fault == 5 || fault == 6) {
            assert(port.recovery_pending && port.recovery_ready && port.refcount == 1 && remote_started);
            assert(retry_delay == 100);
            mode = 34;
            q6afe_reclaim_ports(&afe.port_work.work);
        } else if (fault == 2 || fault == 3) {
            assert(port.recovery_pending && port.refcount == 1 && stops == 1);
            q6afe_reclaim_ports(&afe.port_work.work);
            assert(stops == 1); /* Submitted STOP is never repeated. */
            if (fault == 2) {
                assert(!remote_started);
                late_port_ack(&apr, &port, 0);
                q6afe_reclaim_ports(&afe.port_work.work);
            } else {
                assert(remote_started);
                continue; /* Explicit rejection remains pinned until service removal. */
            }
        }
        assert(!port.recovery_pending && !port.refcount && !remote_started);
        assert(stops == (fault == 4 ? 0 : fault == 1 || fault == 6 ? 2 : 1));
    }
    /* A lost STOP ACK on one port must not strand another ready START. */
    INIT_LIST_HEAD(&afe.port_list);
    struct q6afe_port ports[2] = {0}; stops = 0;
    for (int i = 0; i < 2; i++) {
        ports[i].afe = &afe; ports[i].refcount = 1; ports[i].id = i + 1;
        list_add_tail(&ports[i].node, &afe.port_list);
        struct apr_pkt start = { .hdr.opcode = AFE_PORT_CMD_DEVICE_START };
        mode = 30;
        assert(afe_apr_send_pkt(&afe, &start, &ports[i], start.hdr.opcode, NULL, NULL) == -ETIMEDOUT);
        q6afe_port_put(&ports[i]);
        late_port_ack(&apr, &ports[i], 0);
    }
    mode = 32;
    q6afe_reclaim_ports(&afe.port_work.work);
    assert(stops == 2);
    for (int i = 0; i < 2; i++) {
        assert(ports[i].recovery_pending && !ports[i].recovery_ready && ports[i].refcount == 1);
        late_port_ack(&apr, &ports[i], 0);
    }
    q6afe_reclaim_ports(&afe.port_work.work);
    assert(!ports[0].refcount && !ports[1].refcount && stops == 2);
    return 0;
}
'''
    port_body = shim + structs + callback + send + helper + port_funcs + port_main
    run_c("AFE START timeout pins port; late success STOP/rollback, late rejection, STOP lost ACK and retry", port_body)
    mutant = helper.replace("kref_get(&port->refcount);", "(void)0;")
    run_c("AFE timeout without a retained port reference", shim + structs + callback + send + mutant + port_funcs + port_main, assertion='remote_started && port.recovery_pending && !port.recovery_ready && port.refcount == 2')
    zero_main = r'''
int main(void)
{
    struct apr_device apr = {0};
    struct q6afe afe = { .apr = &apr, .dev = &apr.dev };
    struct device child = { .parent = &apr.dev };
    static unsigned char payload[4]; guard_payload = payload;
    apr.dev.data = &afe; INIT_LIST_HEAD(&afe.late_votes); INIT_LIST_HEAD(&afe.port_list);
    u32 handle = 123;
    mode = 6;
    assert(q6afe_vote_lpass_core_hw(&child, 2, "client", &handle) == -EPROTO);
    assert(!handle && !list_empty(&afe.late_votes));
    int old_sends = sends;
    assert(q6afe_vote_lpass_core_hw(&child, 2, "client", &handle) == -EAGAIN && sends == old_sends);
    struct q6afe_late_vote *pending = container_of(afe.late_votes.next, struct q6afe_late_vote, node);
    assert(!pending->client_handle && !pending->owned);
    q6afe_reclaim_votes(&afe.vote_work.work);
    assert(sends == old_sends); /* Never issue devote with an unproven zero handle. */
    u32 valid_handle = 0x56;
    struct apr_resp_pkt rsp = { .hdr = { .opcode = AFE_CMD_RSP_REMOTE_LPASS_CORE_HW_VOTE_REQUEST,
                                        .token = pending->token },
                               .payload = &valid_handle, .payload_size = sizeof(valid_handle) };
    assert(!q6afe_callback(&apr, &rsp));
    mode = 0;
    q6afe_reclaim_votes(&afe.vote_work.work);
    assert(list_empty(&afe.late_votes) && sends == old_sends + 1);
    return 0;
}
'''
    zero_body = shim + structs + callback + send + helper + vote + unvote + worker + zero_main
    run_c("AFE malformed zero-handle success retains unknown ownership until reconciled", zero_body)
    mutant = helper.replace("/* A malformed success does not establish releasable ownership. */\n\t\t\tlist_add_tail(&vote->node, &afe->late_votes);\n\t\t\tvote = NULL;", "/* old zero-handle rejection discarded ownership */")
    assert mutant != helper
    run_c("AFE zero-handle error without isolation loses the unknown vote", shim + structs + callback + send + mutant + vote + unvote + worker + zero_main, assertion='!handle && !list_empty(&afe.late_votes)')
    return original_shim, structs, callback, helper, vote, unvote


def afe_remove_fixture():
    source = (ROOT / 'sound/soc/qcom/qdsp6/q6afe.c').read_text()
    remove = function(source, 'q6afe_remove')
    if "q6afe_quiesce(" in source:
        remove = function(source, 'q6afe_quiesce') + remove
    callback = function(source, 'q6afe_callback')
    table = re.search(r'static struct apr_driver qcom_q6afe_driver = \{.*?\n\};', source, re.S).group()
    shim = COMMON + r'''
#include <stddef.h>
#define WRITE_ONCE(x,v) ((x)=(v))
#define READ_ONCE(x) (x)
#define msecs_to_jiffies(n) (n)
#define TIMEOUT_MS 3000
#define system_wq NULL
static unsigned long jiffies;
#define APR_BASIC_RSP_RESULT 1
#define AFE_CMD_RSP_REMOTE_LPASS_CORE_HW_VOTE_REQUEST 2
#define of_match_ptr(x) NULL
struct list_head { struct list_head *next,*prev; };
#define container_of(p,t,m) ((t *)((char *)(p)-offsetof(t,m)))
#define INIT_LIST_HEAD(h) ((h)->next=(h)->prev=(h))
#define list_for_each_entry(p,h,m) for(p=container_of((h)->next,__typeof__(*p),m); &(p)->m!=(h); p=container_of(p->m.next,__typeof__(*p),m))
#define list_for_each_entry_safe(p,n,h,m) for(p=container_of((h)->next,__typeof__(*p),m),n=container_of(p->m.next,__typeof__(*p),m); &(p)->m!=(h); p=n,n=container_of(n->m.next,__typeof__(*n),m))
static void list_del(struct list_head *n) { n->prev->next=n->next; n->next->prev=n->prev; }
static void list_add_tail(struct list_head *n,struct list_head *h) { n->prev=h->prev;n->next=h;h->prev->next=n;h->prev=n; }
struct device { void *data; };
struct apr_device { struct device dev; };
struct apr_hdr { uint32_t opcode,token; };
struct apr_resp_pkt { struct apr_hdr hdr; int payload_size; const void *payload; };
struct aprv2_ibasic_rsp_result_t { uint32_t opcode,status; };
struct afe_cmd_rsp_remote_lpass_core_hw_vote_request { uint32_t client_handle; };
struct mutex { int held; };
struct delayed_work { bool pending; };
struct q6afe_port { struct list_head node; bool recovery_pending; int refs,wait; };
struct q6afe_late_vote { struct list_head node; bool owned; };
struct q6afe { struct mutex lock; int response_lock,port_list_lock,wait;
 bool stopping, closing; unsigned long close_deadline; struct q6afe_port *active_port;
 struct delayed_work vote_work,port_work; struct list_head late_votes,port_list; };
static int q6afe_callback_lock, cancellations,children_removed,frees,completions;
#define spin_lock_irqsave(l,f) do { (f)=0; assert(!(*(l))++); } while(0)
#define spin_unlock_irqrestore(l,f) do { (void)(f); assert((*(l))--==1); } while(0)
#define spin_lock(l) assert(!(*(l))++)
#define spin_unlock(l) assert((*(l))--==1)
static void mutex_lock(struct mutex *m) { assert(!m->held++); }
static void mutex_unlock(struct mutex *m) { assert(m->held--==1); }
static void *dev_get_drvdata(struct device *d) { return d->data; }
static void dev_set_drvdata(struct device *d,void *p) { assert(q6afe_callback_lock); d->data=p; }
static void wake_up(int *wait) { (*wait)++; }
static struct q6afe *active_afe;
static struct device *active_dev;
static bool route;
static unsigned release_acks, drain_runs;
static bool mod_delayed_work(void *q, struct delayed_work *w, unsigned long delay)
{ w->pending = true; return true; }
static bool flush_delayed_work(struct delayed_work *w)
{ assert(route && active_afe->closing); drain_runs++; w->pending = false; return true; }
static void cancel_delayed_work_sync(struct delayed_work *w)
{ assert(active_afe->stopping && active_dev->data==active_afe); w->pending=false; cancellations++; }
static void of_platform_depopulate(struct device *d)
{
    assert(d->data==active_afe);
    if (route) {
        assert(active_afe->closing && !active_afe->stopping && !cancellations);
        release_acks++;
    } else {
        assert(cancellations==2 && active_afe->stopping);
    }
    children_removed++;
}
static void test_free(void *p) { assert(!active_dev->data && children_removed); frees++; free(p); }
#define kfree test_free
static void q6afe_port_put(struct q6afe_port *p)
{ assert(!active_dev->data && children_removed && !p->recovery_pending); assert(p->refs--==1); list_del(&p->node); }
static void q6afe_complete_response(struct q6afe *a,const struct apr_hdr *h,uint32_t op,uint32_t status,uint32_t handle) { completions++; }
static int q6afe_probe(struct apr_device *a) { return 0; }
struct apr_driver { int (*probe)(struct apr_device *); void (*remove)(struct apr_device *);
 void (*quiesce)(struct apr_device *);
 int (*callback)(struct apr_device *,const struct apr_resp_pkt *);
 struct { const char *name; const void *of_match_table; } driver; };
'''
    return shim, remove, callback, table


def afe_remove_lifecycle():
    shim, remove, callback, table = afe_remove_fixture()
    main = r'''
int main(void) {
 struct q6afe afe={0}; struct apr_device adev={.dev.data=&afe};
 struct q6afe_port pending={.recovery_pending=true,.refs=1}, user={.refs=1};
 INIT_LIST_HEAD(&afe.port_list); INIT_LIST_HEAD(&afe.late_votes);
 list_add_tail(&pending.node,&afe.port_list); list_add_tail(&user.node,&afe.port_list);
 struct q6afe_late_vote *v=calloc(1,sizeof(*v)); list_add_tail(&v->node,&afe.late_votes);
 active_afe=&afe; active_dev=&adev.dev; afe.active_port=&pending;
 afe.vote_work.pending=afe.port_work.pending=true;
 assert(qcom_q6afe_driver.remove && qcom_q6afe_driver.callback);
 qcom_q6afe_driver.remove(&adev);
 assert(afe.stopping && !adev.dev.data && cancellations==2 && children_removed==1 && frees==1);
 assert(afe.wait==1 && pending.wait==1 && !pending.refs && user.refs==1);
 assert(afe.port_list.next==&user.node && afe.late_votes.next==&afe.late_votes);
 struct apr_resp_pkt reply={.hdr.opcode=APR_BASIC_RSP_RESULT,.payload=(void *)1,.payload_size=8};
 assert(!qcom_q6afe_driver.callback(&adev,&reply) && !completions);
 puts("AFE real driver remove table -> stop/wake/cancel/depopulate/revoke/references PASS");

 struct q6afe online={0};
 INIT_LIST_HEAD(&online.port_list); INIT_LIST_HEAD(&online.late_votes);
 active_afe=&online; adev.dev.data=&online; cancellations=children_removed=0;
 v=calloc(1,sizeof(*v)); v->owned=true; list_add_tail(&v->node,&online.late_votes);
 route=true;
 if (!qcom_q6afe_driver.quiesce)
     return 1;
 qcom_q6afe_driver.quiesce(&adev);
 assert(online.closing && !online.stopping && !v->owned);
 assert(children_removed==1 && release_acks==1 && drain_runs==2);
 route=false;
 qcom_q6afe_driver.remove(&adev);
 assert(online.stopping && !adev.dev.data && cancellations==2 && children_removed==1);
 return 0;
}
'''
    run_c('AFE full real remove and late callback after drvdata revocation', shim + remove + callback + table + main)
    mutant = table.replace('.remove = q6afe_remove,', '.remove = NULL, /* q6afe_remove omitted */')
    assert mutant != table
    run_c('AFE deleting production remove registration', shim + remove + callback + mutant + main, assertion='qcom_q6afe_driver.remove && qcom_q6afe_driver.callback')
    mutant = remove.replace('WRITE_ONCE(afe->stopping, true);', 'WRITE_ONCE(afe->stopping, false);')
    assert mutant != remove
    run_c('AFE deleting production submission stop', shim + mutant + callback + table + main, assertion='active_afe->stopping && active_dev->data==active_afe')


def va_clock_lifecycle():
    source = (ROOT / "sound/soc/codecs/lpass-va-macro.c").read_text()
    bulk_source = (ROOT / "drivers/clk/clk-bulk.c").read_text()
    header = (ROOT / "include/linux/clk.h").read_text()
    bulk = "\n".join(function(bulk_source, n) for n in
                     ["clk_bulk_unprepare", "clk_bulk_prepare", "clk_bulk_disable", "clk_bulk_enable"])
    bulk += "\n".join(function(header, n) for n in
                      ["clk_bulk_prepare_enable", "clk_bulk_disable_unprepare"])
    funcs = "\n".join(function(source, n) for n in
                      ["va_macro_disable_clks", "va_macro_runtime_suspend", "va_macro_runtime_resume"])
    probe = function(source, "va_macro_probe")
    setup = probe[probe.index('\tva->clks[0].id = "macro";'):
                  probe.index('\tpm_runtime_set_autosuspend_delay')]
    shim = COMMON + r'''
#define __must_check
#define pr_err(...) ((void)0)
struct clk { int id, prepared, enabled; };
struct clk_bulk_data { const char *id; struct clk *clk; };
struct regmap { bool cache_only, dirty; };
struct device { void *data; };
struct va_macro {
    struct device *dev; struct regmap *regmap;
    struct clk *macro, *dcodec, *mclk, *npl;
    struct clk_bulk_data clks[4]; bool clks_enabled;
};
static struct clk clocks[4];
static int prepare_error, enable_error, cache_error, syncs;
static int clk_prepare(struct clk *clk)
{
    if (!clk) return 0;
    if (clk->id >= 3 && (!clocks[0].prepared || !clocks[1].prepared)) return -ENODEV;
    if (clk->id == prepare_error) return -EIO;
    assert(!clk->prepared); clk->prepared = 1; return 0;
}
static void clk_unprepare(struct clk *clk)
{
    if (!clk) return;
    assert(clk->prepared && !clk->enabled);
    if (clk->id <= 2) assert(!clocks[2].prepared && !clocks[3].prepared);
    clk->prepared = 0;
}
static int clk_enable(struct clk *clk)
{
    if (!clk) return 0;
    assert(clk->prepared && !clk->enabled);
    if (clk->id == enable_error) return -EIO;
    clk->enabled = 1; return 0;
}
static void clk_disable(struct clk *clk)
{ if (clk) { assert(clk->enabled); clk->enabled = 0; } }
static void *dev_get_drvdata(struct device *dev) { return dev->data; }
static void regcache_cache_only(struct regmap *map, bool value) { map->cache_only = value; }
static void regcache_mark_dirty(struct regmap *map) { map->dirty = true; }
static int regcache_sync(struct regmap *map)
{ assert(!map->cache_only && clocks[0].prepared && clocks[1].prepared && clocks[2].prepared);
  syncs++; if (cache_error) return -EIO; map->dirty = false; return 0; }
static int devm_add_action_or_reset(struct device *dev, void (*fn)(void *), void *data) { return 0; }
'''
    configure = '\nstatic int configure(struct va_macro *va)\n{\n int ret; struct device *dev = va->dev;\n' + setup + '\n return 0;\nerr: return ret;\n}\n'
    main = r'''
int main(void)
{
    for (int optional = 0; optional < 2; optional++) {
        /* Every prepare, enable and regcache failure must unwind ownership. */
        for (int failure = 0; failure <= 9; failure++) {
            for (int i = 0; i < 4; i++) clocks[i] = (struct clk){ .id = i + 1 };
            prepare_error = failure <= 4 ? failure : 0;
            enable_error = failure >= 5 && failure <= 8 ? failure - 4 : 0;
            cache_error = failure == 9; syncs = 0;
            struct regmap map = { .cache_only = true, .dirty = true };
            struct device dev;
            struct va_macro va = { .dev = &dev, .regmap = &map,
                .macro = &clocks[0], .dcodec = &clocks[1], .mclk = &clocks[2],
                .npl = optional ? &clocks[3] : NULL };
            dev.data = &va; assert(!configure(&va));
            bool absent_failure = !optional && (prepare_error == 4 || enable_error == 4);
            bool failed = failure && !absent_failure;
            int ret = va_macro_runtime_resume(&dev);
            assert(ret == (failed ? -EIO : 0));
            if (failed) {
                if (!map.cache_only || !map.dirty || va.clks_enabled) return 2;
            } else {
                if (map.cache_only || map.dirty || !va.clks_enabled) return 3;
                if (va_macro_runtime_suspend(&dev)) return 4;
                if (!map.cache_only || !map.dirty || va.clks_enabled) return 5;
            }
            /* The managed remove action must not double-unprepare a suspended device. */
            va_macro_disable_clks(&va);
            for (int i = 0; i < 4; i++)
                if (clocks[i].prepared || clocks[i].enabled) return 6;
        }
    }
    return 0;
}
'''
    run_c("VA vote-before-MCLK lifecycle and all clock/cache failure rollback", shim + bulk + funcs + configure + main)
    mutant = configure.replace('va->clks[0].clk = va->macro;', 'va->clks[0].clk = va->mclk;')
    mutant = mutant.replace('va->clks[2].clk = va->mclk;', 'va->clks[2].clk = va->macro;')
    run_c("VA former MCLK-before-vote dependency violation", shim + bulk + funcs + mutant + main, assertion='ret == (failed ? -EIO : 0)')


def va_teardown_order():
    source = (ROOT / "sound/soc/codecs/lpass-va-macro.c").read_text()
    runtime = (ROOT / "drivers/base/power/runtime.c").read_text()
    probe = function(source, "va_macro_probe")
    funcs = "\n".join(function(source, n) for n in (
        "va_macro_disable_clks", "va_macro_pds_exit", "va_macro_runtime_suspend", "va_macro_runtime_resume"))
    funcs += "\n".join(function(runtime, n) for n in ("pm_runtime_disable_action", "devm_pm_runtime_enable"))
    shim = importlib.import_module("test-rest-fixes").BOUNDED_PTHREAD + COMMON + r'''
#define IS_ERR(p) ((uintptr_t)(p) >= (uintptr_t)-4095)
#define PTR_ERR(p) ((int)(intptr_t)(p))
#define __iomem
#define GFP_KERNEL 0
#define VA_MACRO_CLK_DIV_2 2
#define VA_MACRO_MCLK_FREQ 9600000
#define CDC_VA_TOP_CSR_SWR_MIC_CTL0 0
#define CDC_VA_TOP_CSR_SWR_MIC_CTL1 1
#define CDC_VA_TOP_CSR_SWR_MIC_CTL2 2
#define CDC_VA_SWR_MIC_CLK_SEL_0_1_MASK 1
#define CDC_VA_SWR_MIC_CLK_SEL_0_1_DIV1 1
#define CDC_VA_CLK_RST_CTRL_SWR_CONTROL 3
#define CDC_VA_SWR_RESET_MASK 1
#define CDC_VA_SWR_RESET_ENABLE 1
#define CDC_VA_SWR_CLK_EN_MASK 2
#define CDC_VA_SWR_CLK_ENABLE 2
#define dev_err(...) ((void)0)
#define dev_warn(...) ((void)0)
#define dev_err_probe(d,e,...) (e)
typedef uint32_t u32;
struct clk { int dummy; };
struct clk_bulk_data { const char *id; struct clk *clk; };
struct device { void *data, *of_node; };
struct platform_device { struct device dev; };
struct regmap { bool cache_only, dirty; };
struct va_macro { struct device *dev; void *pds; struct regmap *regmap;
    struct clk *macro, *dcodec, *mclk, *npl, *fsgen;
    int dmic_clk_div, hw; bool has_swr_master, has_npl_clk;
    struct clk_bulk_data clks[4]; bool clks_enabled; };
struct va_macro_data { bool has_swr_master, has_npl_clk; int version; };
static const struct va_macro_data match_data = {true, true, 1};
static int va_regmap_config, va_macro_component_drv, va_macro_dais[1];
struct action { void (*fn)(void *); void *data; };
static struct action actions[8];
static int count, registrations, fail_at;
static bool pds_attached, runtime_enabled, component_bound, clocks_on, teardown;
static bool callback_active, callback_started;
static _Thread_local bool in_callback;
static pthread_t callback_thread;
static sem_t callback_entered, resume_callback, disabling_pm;
static struct clk test_clock;
static struct regmap map;
static void *devm_kzalloc(struct device *d, size_t size, int flags) { return calloc(1, size); }
static struct clk *devm_clk_get(struct device *d, const char *name) { return &test_clock; }
#define devm_clk_get_optional devm_clk_get
static void *lpass_macro_pds_init(struct device *dev) { assert(!pds_attached); pds_attached = true; return (void *)1; }
static void lpass_macro_pds_exit(void *pds)
{ assert(pds_attached && !clocks_on && !runtime_enabled && !component_bound && !callback_active); pds_attached = false; }
static int devm_add_action_or_reset(struct device *dev, void (*fn)(void *), void *data)
{
    if (++registrations == fail_at) { fn(data); return -ENOMEM; }
    assert(count < 8); actions[count++] = (struct action){ fn, data }; return 0;
}
static int of_property_read_u32(void *node, const char *name, u32 *value) { return -ENOENT; }
static int va_macro_validate_dmic_sample_rate(u32 rate, struct va_macro *va) { return 1; }
static void *devm_platform_ioremap_resource(struct platform_device *p, int index) { return &map; }
static void *devm_regmap_init_mmio(struct device *d, void *base, void *config) { return &map; }
static void dev_set_drvdata(struct device *d, void *data) { d->data = data; }
static void *dev_get_drvdata(struct device *d) { return d->data; }
static const void *of_device_get_match_data(struct device *d) { return &match_data; }
static int clk_set_rate(struct clk *c, unsigned rate) { return 0; }
static void pm_runtime_set_autosuspend_delay(struct device *d, int delay) { assert(delay == 100); }
static void pm_runtime_use_autosuspend(struct device *d) { }
static void pm_runtime_enable(struct device *d) { assert(pds_attached && !runtime_enabled); runtime_enabled = true; }
static void pm_runtime_dont_use_autosuspend(struct device *d) { }
static void pm_runtime_disable(struct device *d)
{
    assert(runtime_enabled && !component_bound);
    if (callback_started) {
        sem_post(&disabling_pm);
        assert(!pthread_join(callback_thread, NULL));
        callback_started = false;
    }
    assert(!callback_active); runtime_enabled = false;
}
static int clk_bulk_prepare_enable(int num, struct clk_bulk_data *clks)
{ assert(pds_attached && runtime_enabled && !clocks_on); clocks_on = true; return 0; }
static void clk_bulk_disable_unprepare(int num, const struct clk_bulk_data *clks)
{ assert(pds_attached && clocks_on && (!teardown || in_callback || !runtime_enabled)); clocks_on = false; }
static void regcache_cache_only(struct regmap *m, bool b) { m->cache_only = b; }
static void regcache_mark_dirty(struct regmap *m) { m->dirty = true; }
static int regcache_sync(struct regmap *m) { assert(clocks_on); m->dirty = false; return 0; }
static int va_macro_runtime_resume(struct device *d);
static int va_macro_runtime_suspend(struct device *d);
static int pm_runtime_resume_and_get(struct device *d) { assert(runtime_enabled); return va_macro_runtime_resume(d); }
static int pm_runtime_put_autosuspend(struct device *d) { return 0; }
static int pm_runtime_put_sync_suspend(struct device *d) { return va_macro_runtime_suspend(d); }
static void lpass_macro_set_codec_version(int version) { }
static int va_macro_set_lpass_codec_version(struct va_macro *va) { return 0; }
static int regmap_update_bits(struct regmap *m, int reg, int mask, int value) { assert(clocks_on); return 0; }
static void component_unregister(void *dev) { assert(component_bound && runtime_enabled); component_bound = false; }
static int devm_snd_soc_register_component(struct device *d, const void *drv, const void *dais, size_t num)
{ assert(runtime_enabled && clocks_on && !component_bound); component_bound = true; return devm_add_action_or_reset(d, component_unregister, d); }
static int va_macro_register_fsgen_output(struct va_macro *va) { return 0; }
static struct clk *devm_clk_hw_get_clk(struct device *d, void *hw, const char *name) { return &test_clock; }
static void unwind(void)
{ while (count) { struct action a = actions[--count]; a.fn(a.data); } }
static void *unwind_thread(void *arg) { unwind(); return NULL; }
static void *pending_callback(void *arg)
{
    in_callback = true; callback_active = true;
    sem_post(&callback_entered); sem_wait(&resume_callback);
    assert(!va_macro_runtime_suspend(arg));
    callback_active = false; return NULL;
}
'''
    main = r'''
int main(void)
{
    for (int failure = 0; failure <= 4; failure++) {
        struct platform_device pdev = {0};
        count = registrations = 0; fail_at = failure;
        pds_attached = runtime_enabled = component_bound = clocks_on = teardown = false;
        int ret = va_macro_probe(&pdev);
        assert(ret == (failure ? -ENOMEM : 0));
        struct va_macro *va = pdev.dev.data;
        teardown = true;
        if (!ret) {
            assert(registrations == 4 && runtime_enabled && component_bound && clocks_on);
            sem_init(&callback_entered, 0, 0); sem_init(&resume_callback, 0, 0); sem_init(&disabling_pm, 0, 0);
            callback_started = true;
            assert(!pthread_create(&callback_thread, NULL, pending_callback, &pdev.dev));
            sem_wait(&callback_entered);
            pthread_t remover; assert(!pthread_create(&remover, NULL, unwind_thread, NULL));
            sem_wait(&disabling_pm);
            assert(callback_active && clocks_on && pds_attached);
            sem_post(&resume_callback); assert(!pthread_join(remover, NULL));
        } else { unwind(); }
        assert(!pds_attached && !runtime_enabled && !component_bound && !clocks_on && !callback_active);
        if (va) { assert(!va->clks_enabled); free(va); }
    }
    return 0;
}
'''
    run_c("VA full production probe + real runtime callbacks + devres LIFO and callback drain", shim + funcs + probe + main)
    registration = '\tret = devm_pm_runtime_enable(dev);'
    assert probe.count(registration) == 1
    mutant = probe.replace(registration, '\tret = 0; /* devm_pm_runtime_enable removed */')
    run_c("VA deleting production PM registration", shim + funcs + mutant + main, assertion='runtime_enabled')
    block = '\tret = devm_pm_runtime_enable(dev);\n\tif (ret)\n\t\tgoto err;\n'
    assert probe.count(block) == 1
    mutant = probe.replace(block, '').replace('\tva->clks[0].id = "macro";', block + '\tva->clks[0].id = "macro";')
    run_c("VA moving production PM registration before clock release action", shim + funcs + mutant + main, assertion='pds_attached && clocks_on && (!teardown || in_callback || !runtime_enabled)')


def tfa_cache_contract():
    source = (ROOT / "sound/soc/codecs/tfa9874.c").read_text()
    core_source = (ROOT / "drivers/base/regmap/regmap.c").read_text()
    core = "\n".join(function(core_source, n) for n in
                     ["regmap_writeable", "regmap_readable", "regmap_volatile"])
    defines = "\n".join(line for line in source.splitlines() if line.startswith("#define TFA9874_")) + "\n"
    declarations = re.search(r"struct tfa9874 \{.*?\n\};", source, re.S).group()
    declarations += "\n".join(re.search(r"static const struct reg_sequence " + name + r"\[\] = \{.*?\n\};", source, re.S).group()
                              for name in ["tfa9874_init_0a74", "tfa9874_init_0b74", "tfa9874_init_0c74"])
    policy = "\n".join(function(source, n) for n in
                       ["tfa9874_runtime_reg", "tfa9874_readable_reg", "tfa9874_writeable_reg", "tfa9874_volatile_reg"])
    config = re.search(r"static const struct regmap_config tfa9874_regmap = \{.*?\n\};", source, re.S).group()
    funcs = "\n".join(function(source, n) for n in
                      ["tfa9874_unlock_protected_regs", "tfa9874_do_init_sequence", "tfa9874_write_init_sequence", "tfa9874_hw_reset",
                       "tfa9874_power_down", "tfa9874_suspend", "tfa9874_resume"])
    shim = COMMON + r'''
#define READ_ONCE(x) (x)
#define WRITE_ONCE(x, v) ((x) = (v))
#define BIT(n) (1U << (n))
#define GENMASK(high, low) (((1U << ((high) + 1)) - 1) & ~((1U << (low)) - 1))
#define REGCACHE_RBTREE 1
#define dev_warn(...) ((void)0)
#define dev_err(...) ((void)0)
#define usleep_range(...) ((void)0)
struct device { void *data; };
struct gpio_desc { int dummy; };
struct snd_soc_component { struct device *dev; };
struct reg_sequence { unsigned int reg, def; };
struct regmap_config {
    int reg_bits, val_bits, max_register, cache_type;
    bool (*readable_reg)(struct device *, unsigned int);
    bool (*writeable_reg)(struct device *, unsigned int);
    bool (*volatile_reg)(struct device *, unsigned int);
};
struct regmap {
    struct device *dev;
    bool max_register_is_set; unsigned int max_register;
    void *reg_read, *rd_table, *wr_table, *volatile_table, *cache_ops;
    struct { void *format_write; } format;
    bool (*readable_reg)(struct device *, unsigned int);
    bool (*writeable_reg)(struct device *, unsigned int);
    bool (*volatile_reg)(struct device *, unsigned int);
    unsigned int hw[256], cache[256]; bool valid[256];
    bool bypass, cache_only, dirty, syncing;
    unsigned int revision;
};
static bool regmap_check_range_table(struct regmap *map, unsigned int reg, const void *table)
{ assert(!"range table unexpectedly used"); return false; }
static void *dev_get_drvdata(struct device *dev) { return dev->data; }
static struct regmap *active_map;
static int operations, fail_at, bad_sync_writes, nonce;
static int regmap_write(struct regmap *map, unsigned int reg, unsigned int value);
static int regmap_read(struct regmap *map, unsigned int reg, unsigned int *value);
static int regmap_update_bits(struct regmap *map, unsigned int reg, unsigned int mask, unsigned int value);
static int regmap_multi_reg_write(struct regmap *map, const struct reg_sequence *seq, unsigned int n);
static void regcache_cache_bypass(struct regmap *map, bool bypass) { map->bypass = bypass; }
static void regcache_cache_only(struct regmap *map, bool only) { map->cache_only = only; }
static void regcache_mark_dirty(struct regmap *map) { map->dirty = true; }
static int regcache_sync(struct regmap *map);
static void gpiod_set_value_cansleep(struct gpio_desc *gpio, int level);
static void *snd_soc_component_get_drvdata(struct snd_soc_component *c) { return c->dev->data; }
'''
    bus = r'''
static bool bus_fault(void) { return ++operations == fail_at; }
static int regmap_write(struct regmap *map, unsigned int reg, unsigned int value)
{
    if (!regmap_writeable(map, reg)) return -EACCES;
    if (!map->bypass && !regmap_volatile(map, reg)) {
        map->cache[reg] = value; map->valid[reg] = true;
    }
    if (map->cache_only) return 0;
    if (bus_fault()) return -EIO;
    if (map->syncing && !tfa9874_runtime_reg(reg)) bad_sync_writes++;
    map->hw[reg] = reg == TFA9874_SYS_CTRL ? value & ~BIT(TFA9874_SYS_CTRL_I2CR) : value;
    return 0;
}
static int regmap_read(struct regmap *map, unsigned int reg, unsigned int *value)
{
    if (!regmap_readable(map, reg)) return -EACCES;
    if (!map->bypass && !regmap_volatile(map, reg) && map->valid[reg]) {
        *value = map->cache[reg]; return 0;
    }
    if (map->cache_only) return -EBUSY;
    if (bus_fault()) return -EIO;
    *value = map->hw[reg];
    if (!map->bypass && !regmap_volatile(map, reg)) {
        map->cache[reg] = *value; map->valid[reg] = true;
    }
    return 0;
}
static int regmap_update_bits(struct regmap *map, unsigned int reg, unsigned int mask, unsigned int value)
{
    unsigned int old; int ret = regmap_read(map, reg, &old); if (ret) return ret;
    value = (old & ~mask) | (value & mask);
    return old == value ? 0 : regmap_write(map, reg, value);
}
static int regmap_multi_reg_write(struct regmap *map, const struct reg_sequence *seq, unsigned int n)
{
    for (unsigned int i = 0; i < n; i++) {
        int ret = regmap_write(map, seq[i].reg, seq[i].def); if (ret) return ret;
    }
    return 0;
}
static int regcache_sync(struct regmap *map)
{
    if (map->cache_only) return -EBUSY;
    if (!map->dirty) return 0;
    map->syncing = true;
    for (unsigned int reg = 0; reg < 256; reg++) {
        if (!map->valid[reg] || regmap_volatile(map, reg) ||
            !regmap_writeable(map, reg)) continue;
        if (regmap_write(map, reg, map->cache[reg])) { map->syncing = false; return -EIO; }
    }
    map->syncing = map->dirty = false;
    return 0;
}
static void gpiod_set_value_cansleep(struct gpio_desc *gpio, int level)
{
    if (!level) return;
    memset(active_map->hw, 0, sizeof(active_map->hw));
    active_map->hw[TFA9874_SYS_CTRL] = BIT(TFA9874_SYS_CTRL_PWDN);
    active_map->hw[TFA9874_REVISION] = active_map->revision;
    active_map->hw[TFA9874_KEY2_READBACK] = ++nonce;
}
'''
    main = r'''
static const unsigned int runtime_regs[] = { 0, 1, 2, 0x20, 0x21, 0x22, 0x23, 0x26 };
static const unsigned int runtime_values[] = { 0x19, 0x14, 0x2208, 0x40, 0x41f1, 0x3c, 0x3, 0x1 };
static int one_resume(unsigned int revision, int failure)
{
    struct regmap map = { .revision = revision };
    struct gpio_desc gpio;
    struct tfa9874 tfa = { .regmap = &map, .reset_gpiod = &gpio, .revision = revision };
    struct device dev = { .data = &tfa };
    struct snd_soc_component component = { .dev = &dev };
    map.dev = &dev; map.max_register_is_set = true; map.max_register = 255;
    map.reg_read = map.cache_ops = (void *)1;
    map.readable_reg = tfa9874_regmap.readable_reg;
    map.writeable_reg = tfa9874_regmap.writeable_reg;
    map.volatile_reg = tfa9874_regmap.volatile_reg;
    active_map = &map; operations = fail_at = bad_sync_writes = 0;
    tfa9874_hw_reset(&tfa);
    regcache_cache_bypass(&map, true);
    assert(!tfa9874_write_init_sequence(&dev, &map, revision));
    regcache_cache_bypass(&map, false);
    for (unsigned int i = 0; i < ARRAY_SIZE(runtime_regs); i++)
        assert(!regmap_write(&map, runtime_regs[i], runtime_values[i]));
    /* A debug register dump must not cache commands, status or key readback. */
    for (unsigned int reg = 0; reg < 256; reg++) {
        unsigned int value;
        (void)regmap_read(&map, reg, &value);
        assert(!map.valid[reg] || tfa9874_runtime_reg(reg));
    }
    /* Commands/trims stay inaccessible once their bypassed transaction ends. */
    for (unsigned int reg = 0; reg < 256; reg++)
        if (!tfa9874_runtime_reg(reg) && regmap_write(&map, reg, 0xa5a5) != -EACCES)
            return 9;
    assert(!tfa9874_suspend(&component));
    operations = 0; fail_at = failure;
    int ret = tfa9874_resume(&component);
    if (map.bypass || tfa.initializing) return 2;
    if (ret) {
        if (!map.cache_only || ret != -EIO) return 3;
        return 0;
    }
    if (failure) return 8; /* Every requested fault must have been reached. */
    if (map.cache_only || bad_sync_writes) return 4;
    for (unsigned int i = 0; i < ARRAY_SIZE(runtime_regs); i++)
        assert(map.hw[runtime_regs[i]] == runtime_values[i]);
    if (map.valid[TFA9874_KEY2_READBACK] || map.valid[TFA9874_KEY1] || map.valid[TFA9874_KEY2]) return 6;
    if (map.hw[TFA9874_KEY2_PROTECTED_MSB] != ((map.hw[TFA9874_KEY2_READBACK] ^ TFA9874_KEY2_XOR) & 0xffff)) return 7;
    return 0;
}
int main(void)
{
    unsigned int revisions[] = { 0xa74, 0xb74, 0xc74 };
    for (unsigned int r = 0; r < ARRAY_SIZE(revisions); r++) {
        if (one_resume(revisions[r], 0)) return 1;
        int successful_operations = operations;
        /* Inject a bus failure at every init/read/update/cache-sync transfer. */
        for (int fault = 1; fault <= successful_operations; fault++)
            if (one_resume(revisions[r], fault)) return 2;
        if (one_resume(revisions[r], 0)) return 3;
    }
    return 0;
}
'''
    body = shim + defines + declarations + policy + config + core + bus + funcs + main
    run_c("TFA runtime-only cache and bypassed init across all revisions/bus failures", body)
    mutant = funcs.replace("\tregcache_cache_bypass(regmap, true);\n", "")
    run_c("TFA init overwrites saved runtime controls", shim + defines + declarations + policy + config + core + bus + mutant + main, assertion='map.hw[runtime_regs[i]] == runtime_values[i]')
    mutant = config.replace(".readable_reg = tfa9874_readable_reg,", ".readable_reg = allow_all,")
    mutant = mutant.replace(".writeable_reg = tfa9874_writeable_reg,", ".writeable_reg = allow_all,")
    mutant = mutant.replace(".volatile_reg = tfa9874_volatile_reg,", ".volatile_reg = none_volatile,")
    permissive = '\nstatic bool allow_all(struct device *d, unsigned int r) { return true; }\nstatic bool none_volatile(struct device *d, unsigned int r) { return false; }\n'
    run_c("TFA old unbounded cache seeds command/readback state", shim + defines + declarations + policy + permissive + mutant + core + bus + funcs + main, assertion='!map.valid[reg] || tfa9874_runtime_reg(reg)')


def tfa_teardown_order():
    source = (ROOT / "sound/soc/codecs/tfa9874.c").read_text()
    devres = (ROOT / "sound/soc/soc-devres.c").read_text()
    declarations = re.search(r"struct tfa9874 \{.*?\n\};", source, re.S).group()
    funcs = "\n".join(function(source, n) for n in
                      ["tfa9874_hw_reset", "tfa9874_power_down", "tfa9874_i2c_probe"])
    funcs = "\n".join(function(devres, n) for n in
                      ["devm_component_release", "devm_snd_soc_register_component"]) + funcs
    shim = COMMON + r'''
#define WRITE_ONCE(x, v) ((x) = (v))
#define BIT(n) (1U << (n))
#define IS_ERR(p) ((uintptr_t)(p) >= (uintptr_t)-4095)
#define PTR_ERR(p) ((int)(intptr_t)(p))
#define GFP_KERNEL 0
#define GPIOD_OUT_LOW 0
#define dev_err(...) ((void)0)
#define dev_warn(...) ((void)0)
#define usleep_range(...) ((void)0)
#define TFA9874_SYS_CTRL 0
#define TFA9874_SYS_CTRL_PWDN 0
#define TFA9874_SYS_CTRL_I2CR 1
#define TFA9874_REVISION 3
#define TFA9874_REVISION_REV_MSK 0xff
#define TFA9874_REVISION_ID 0x74
struct device { void *data; };
struct i2c_client { struct device dev; };
struct gpio_desc { bool asserted; };
struct regmap { struct device *dev; bool live, cache_only, bypass; };
struct snd_soc_component_driver { int dummy; };
struct snd_soc_dai_driver { int dummy; };
static const struct snd_soc_component_driver tfa9874_component = {0};
static struct snd_soc_dai_driver tfa9874_dai;
static const int tfa9874_regmap;
struct action { void (*simple)(void *); void (*native)(struct device *, void *); void *data; };
struct resource { void (*release)(struct device *, void *); };
static struct action actions[8];
static struct regmap map;
static struct gpio_desc gpio;
static int count, mode, powerdowns;
static bool component_bound;
static void dev_set_drvdata(struct device *dev, void *data) { dev->data = data; }
static void *devm_kzalloc(struct device *dev, size_t size, int flags) { return calloc(1, size); }
static void *devm_gpiod_get_optional(struct device *dev, const char *id, int flags)
{ gpio.asserted = false; return mode == 10 ? NULL : &gpio; }
static int dev_err_probe(struct device *dev, int ret, const char *message) { return ret; }
static void release_regmap(void *data)
{ assert(map.live && !component_bound && powerdowns == 1 && !map.bypass); map.live = false; }
static void *devm_regmap_init_i2c(struct i2c_client *i2c, const void *config)
{
    map = (struct regmap){ .dev = &i2c->dev, .live = true };
    actions[count++] = (struct action){ .simple = release_regmap };
    return &map;
}
static int devm_add_action_or_reset(struct device *dev, void (*fn)(void *), void *data)
{
    if (mode == 3) { fn(data); return -ENOMEM; }
    actions[count++] = (struct action){ .simple = fn, .data = data }; return 0;
}
static void *devres_alloc(void (*fn)(struct device *, void *), size_t size, int flags)
{
    if (mode == 9) return NULL;
    struct resource *r = calloc(1, sizeof(*r) + size); assert(r); r->release = fn; return r + 1;
}
static void devres_add(struct device *dev, void *data)
{
    struct resource *r = (struct resource *)data - 1;
    actions[count++] = (struct action){ .native = r->release, .data = data };
}
static void devres_free(void *data) { free((struct resource *)data - 1); }
static int snd_soc_register_component(struct device *dev, const struct snd_soc_component_driver *c,
                                      struct snd_soc_dai_driver *d, int n)
{ assert(map.live); if (mode == 2) return -EIO; component_bound = true; return 0; }
static void snd_soc_unregister_component_by_driver(struct device *dev, const struct snd_soc_component_driver *c)
{ assert(component_bound && map.live && !powerdowns); component_bound = false; }
static void regcache_cache_only(struct regmap *m, bool value) { m->cache_only = value; }
static void regcache_cache_bypass(struct regmap *m, bool value) { m->bypass = value; }
static void regcache_mark_dirty(struct regmap *m) { }
static struct device *regmap_get_device(struct regmap *m) { return m->dev; }
static int regmap_read(struct regmap *m, unsigned int reg, unsigned int *value)
{ assert(m->live); if (mode == 4) return -EIO; *value = mode == 5 ? 0 : 0xa74; return 0; }
static int regmap_write(struct regmap *m, unsigned int reg, unsigned int value)
{
    assert(m->live && !component_bound && !m->cache_only && m->bypass);
    if (value == BIT(TFA9874_SYS_CTRL_PWDN)) { powerdowns++; return mode == 8 ? -EIO : 0; }
    return mode == 7 ? -EIO : 0;
}
static int tfa9874_write_init_sequence(struct device *dev, struct regmap *m, unsigned int revision)
{ return mode == 6 ? -EIO : 0; }
/* Cache policy itself is executed separately by tfa_cache_contract. */
static int tfa9874_init_cache(struct regmap *m)
{ assert(m->live && !m->bypass && !component_bound); return mode == 11 ? -EIO : 0; }
static void gpiod_set_value_cansleep(struct gpio_desc *g, int value) { assert(g); g->asserted = value; }
static void unwind(struct device *dev)
{
    while (count) {
        struct action a = actions[--count];
        if (a.simple) a.simple(a.data);
        else { a.native(dev, a.data); devres_free(a.data); }
    }
}
'''
    main = r'''
int main(void)
{
    int errors[] = { 0, 0, -EIO, -ENOMEM, -EIO, -ENODEV, -EIO, -EIO, 0, -ENOMEM, 0, -EIO };
    for (mode = 0; mode < (int)ARRAY_SIZE(errors); mode++) {
        struct i2c_client i2c = {0};
        count = powerdowns = 0; component_bound = false;
        int ret = tfa9874_i2c_probe(&i2c);
        if (ret != errors[mode]) return 1;
        if (mode == 1) map.cache_only = true; /* remove a suspended amplifier */
        unwind(&i2c.dev);
        if (map.live || component_bound || powerdowns != 1) return 2;
        if (mode != 10 && !gpio.asserted) return 3;
        free(i2c.dev.data);
    }
    return 0;
}
'''
    run_c("TFA ASoC unregister precedes final bus powerdown on remove/probe failures", shim + declarations + funcs + main)
    mutant = main.replace("        unwind(&i2c.dev);", "        if (!ret) tfa9874_power_down(i2c.dev.data);\n        unwind(&i2c.dev);")
    run_c("TFA old remove powers down a still-registered component", shim + declarations + funcs + mutant, assertion='m->live && !component_bound && !m->cache_only && m->bypass')


def afe_transaction_isolation(parts):
    shim, structs, callback, helper, vote, unvote = parts
    shim = shim.replace(", callback_ret", "").replace("static unsigned char *guard_payload;", "")
    shim = shim.replace("static int remote_votes;", "").replace("static u32 next_handle;", "")
    shim = shim.replace("static bool remote_started;", "").replace("static int stops;", "")
    shim = shim.replace('#include <sys/mman.h>', '#include <sys/mman.h>\n#include <pthread.h>\n#include <time.h>')
    shim = shim.replace('#define READ_ONCE(x) (x)', '#define READ_ONCE(x) __atomic_load_n(&(x), __ATOMIC_ACQUIRE)')
    shim = shim.replace('#define WRITE_ONCE(x, v) ((x) = (v))', '#define WRITE_ONCE(x, v) __atomic_store_n(&(x), (v), __ATOMIC_RELEASE)')
    shim = shim.replace('struct mutex { bool held; };', 'struct mutex { pthread_mutex_t mutex; bool held; };')
    shim = shim.replace('typedef struct { bool held; } spinlock_t;', 'typedef struct { pthread_mutex_t mutex; } spinlock_t;')
    shim = shim.replace('#define spin_lock_irqsave(lock, flags) ((flags) = 0, assert(!(lock)->held), (lock)->held = true)',
                        '#define spin_lock_irqsave(lock, flags) ((flags) = 0, (void)pthread_mutex_lock(&(lock)->mutex))')
    shim = shim.replace('#define spin_unlock_irqrestore(lock, flags) ((void)(flags), assert((lock)->held), (lock)->held = false)',
                        '#define spin_unlock_irqrestore(lock, flags) ((void)(flags), (void)pthread_mutex_unlock(&(lock)->mutex))')
    shim = shim.replace('#define spin_lock(lock) assert(!(lock)->held); (lock)->held = true',
                        '#define spin_lock(lock) pthread_mutex_lock(&(lock)->mutex)')
    shim = shim.replace('#define spin_unlock(lock) assert((lock)->held); (lock)->held = false',
                        '#define spin_unlock(lock) pthread_mutex_unlock(&(lock)->mutex)')
    shim = shim.replace('typedef int wait_queue_head_t;', 'typedef struct { pthread_mutex_t mutex; pthread_cond_t cond; } wait_queue_head_t;')
    shim = shim.replace('static void mutex_lock(struct mutex *m) { assert(!m->held); m->held = true; }',
                        'static void mutex_lock(struct mutex *m) { pthread_mutex_lock(&m->mutex); assert(!m->held); m->held = true; }')
    shim = shim.replace('static void mutex_unlock(struct mutex *m) { assert(m->held); m->held = false; }',
                        'static void mutex_unlock(struct mutex *m) { assert(m->held); m->held = false; pthread_mutex_unlock(&m->mutex); }')
    shim = shim.replace('static void wake_up(wait_queue_head_t *wait) { wakes++; }',
                        'static void wake_up(wait_queue_head_t *wait) { pthread_mutex_lock(&wait->mutex); wakes++; pthread_cond_broadcast(&wait->cond); pthread_mutex_unlock(&wait->mutex); }')
    shim = shim.replace('#define wait_event_timeout(wait, condition, timeout) ((void)&(wait), (void)(timeout), (condition) ? 1 : 0)', r'''#define wait_event_timeout(wait, condition, timeout) ({ \
    (void)(timeout); \
    struct timespec deadline; clock_gettime(CLOCK_REALTIME, &deadline); \
    deadline.tv_nsec += 200000000; \
    if (deadline.tv_nsec >= 1000000000) { deadline.tv_sec++; deadline.tv_nsec -= 1000000000; } \
    pthread_mutex_lock(&(wait).mutex); \
    while (!(condition)) { \
        int wait_ret = pthread_cond_timedwait(&(wait).cond, &(wait).mutex, &deadline); \
        if (wait_ret == ETIMEDOUT) break; \
        assert(!wait_ret); \
    } \
    int completed = !!(condition); pthread_mutex_unlock(&(wait).mutex); completed; \
})''')
    transport = r'''
static struct apr_hdr stale_header, latest_header;
static pthread_mutex_t transport_lock = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t transport_cond = PTHREAD_COND_INITIALIZER;
static struct apr_hdr queued[3];
static int queued_count, attempted;
static void basic_response(struct apr_device *apr, const struct apr_hdr *request,
                           u32 command, u32 status)
{
    struct aprv2_ibasic_rsp_result_t payload = { command, status };
    struct apr_resp_pkt response = { .hdr = *request, .payload = &payload,
                                    .payload_size = sizeof(payload) };
    response.hdr.opcode = APR_BASIC_RSP_RESULT;
    assert(!q6afe_callback(apr, &response));
}
static void vote_response(struct apr_device *apr, const struct apr_hdr *request, u32 handle)
{
    struct apr_resp_pkt response = { .hdr = *request, .payload = &handle,
                                    .payload_size = sizeof(handle) };
    response.hdr.opcode = AFE_CMD_RSP_REMOTE_LPASS_CORE_HW_VOTE_REQUEST;
    assert(!q6afe_callback(apr, &response));
}
static int apr_send_pkt(struct apr_device *apr, struct apr_pkt *pkt)
{
    struct q6afe *afe = dev_get_drvdata(&apr->dev);
    assert(afe->lock.held && afe->waiting && pkt->hdr.token > AFE_CLK_TOKEN);
    latest_header = pkt->hdr;
    if (mode == 10) {
        pthread_mutex_lock(&transport_lock);
        assert(queued_count < 3); queued[queued_count++] = pkt->hdr;
        pthread_cond_broadcast(&transport_cond); pthread_mutex_unlock(&transport_lock);
        return 0;
    }
    sends++;
    if (mode == 0) return 0; /* no response: save this token for a late reply */
    if (mode == 1) {
        basic_response(apr, &stale_header, pkt->hdr.opcode, 0);
        assert(!READ_ONCE(afe->completed));
    } else if (mode == 2) {
        basic_response(apr, &pkt->hdr, pkt->hdr.opcode + 1, 0);
        assert(!READ_ONCE(afe->completed));
    } else if (mode == 4) {
        vote_response(apr, &stale_header, 0xdead);
        assert(!READ_ONCE(afe->completed));
    } else if (mode == 5) {
        basic_response(apr, &stale_header, stale_header.opcode, 0);
        assert(!READ_ONCE(afe->completed));
    } else if (mode == 6) {
        vote_response(apr, &pkt->hdr, 0xdead); /* right token, wrong response domain */
        assert(!READ_ONCE(afe->completed));
    } else if (mode == 7) {
        basic_response(apr, &pkt->hdr, pkt->hdr.opcode, 0);
        assert(!READ_ONCE(afe->completed));
    }
    if (pkt->hdr.opcode == AFE_CMD_REMOTE_LPASS_CORE_HW_VOTE_REQUEST)
        vote_response(apr, &pkt->hdr, 0xabcd);
    else
        basic_response(apr, &pkt->hdr, pkt->hdr.opcode, mode == 8 ? 3 : 0);
    if (mode == 3 || mode == 7) {
        basic_response(apr, &pkt->hdr, pkt->hdr.opcode, 3);
        assert(!afe->active_port || !afe->active_port->result.status);
        assert(afe->active_port || !afe->result.status);
    }
    return 0;
}
'''
    main = r'''
static void init_wait(wait_queue_head_t *wait)
{ pthread_mutex_init(&wait->mutex, NULL); pthread_cond_init(&wait->cond, NULL); }
struct call { struct q6afe *afe; struct q6afe_port *port; struct device *dev;
              u32 opcode, handle; int ret; };
static void *request_thread(void *data)
{
    struct call *call = data;
    pthread_mutex_lock(&transport_lock); attempted++;
    pthread_cond_broadcast(&transport_cond); pthread_mutex_unlock(&transport_lock);
    if (!call->port)
        call->ret = q6afe_vote_lpass_core_hw(call->dev, 2, "client", &call->handle);
    else {
        struct apr_pkt pkt = { .hdr.opcode = call->opcode };
        call->ret = afe_apr_send_pkt(call->afe, &pkt, call->port, call->opcode, NULL, NULL);
    }
    return NULL;
}
static int run_packet(struct q6afe *afe, struct q6afe_port *port, u32 opcode)
{
    struct apr_pkt pkt = { .hdr.opcode = opcode };
    int ret = afe_apr_send_pkt(afe, &pkt, port, opcode, NULL, NULL);
    assert(!afe->waiting && !afe->active_port);
    return ret;
}
int main(void)
{
    struct apr_device apr = {0};
    struct q6afe afe = { .apr = &apr, .dev = &apr.dev };
    struct device child = { .parent = &apr.dev };
    struct q6afe_port ports[2] = {0};
    pthread_mutex_init(&afe.lock.mutex, NULL);
    pthread_mutex_init(&afe.response_lock.mutex, NULL);
    pthread_mutex_init(&afe.port_list_lock.mutex, NULL);
    init_wait(&afe.wait); init_wait(&ports[0].wait); init_wait(&ports[1].wait);
    apr.dev.data = &afe; INIT_LIST_HEAD(&afe.late_votes); INIT_LIST_HEAD(&afe.port_list);
    u32 handle;
    mode = 0;
    if (run_packet(&afe, NULL, AFE_SVC_CMD_SET_PARAM) != -ETIMEDOUT) return 1;
    stale_header = latest_header;
    mode = 1; if (run_packet(&afe, NULL, AFE_SVC_CMD_SET_PARAM)) return 2;
    mode = 2; if (run_packet(&afe, &ports[0], AFE_PORT_CMD_DEVICE_START)) return 3;
    mode = 3; if (run_packet(&afe, &ports[0], AFE_PORT_CMD_DEVICE_STOP)) return 4;
    mode = 0;
    if (q6afe_vote_lpass_core_hw(&child, 2, "client", &handle) != -ETIMEDOUT) return 5;
    stale_header = latest_header;
    mode = 4; if (run_packet(&afe, &ports[0], AFE_PORT_CMD_DEVICE_START)) return 6;
    clear_late_votes(&afe); /* late handle was retained; next scenario is a fresh generation */
    stale_header = latest_header;
    mode = 5;
    if (q6afe_vote_lpass_core_hw(&child, 2, "client", &handle) || handle != 0xabcd) return 7;
    mode = 6; if (run_packet(&afe, &ports[1], AFE_PORT_CMD_DEVICE_START)) return 8;
    clear_late_votes(&afe); /* Independent vote scenario. */
    mode = 7;
    if (q6afe_vote_lpass_core_hw(&child, 2, "client", &handle) || handle != 0xabcd) return 9;
    mode = 8; if (q6afe_unvote_lpass_core_hw(&child, 2, handle) != -EINVAL) return 10;
    mode = 9;
    int unvote_sends = sends;
    assert(q6afe_unvote_lpass_core_hw(&child, 2, handle) == -EINVAL && sends == unvote_sends);
    clear_late_votes(&afe); /* Rejected revoke requires service reset. */
    assert(!q6afe_vote_lpass_core_hw(&child, 2, "client", &handle));
    if (q6afe_unvote_lpass_core_hw(&child, 2, handle)) return 11;
    q6afe_token = UINT32_MAX;
    mode = 3;
    if (run_packet(&afe, NULL, AFE_SVC_CMD_SET_PARAM) || latest_header.token != AFE_CLK_TOKEN + 1)
        return 12;
    /* Two ports and a global vote race for the mutex; IRQ replies arrive independently. */
    struct call calls[] = {
        { .afe = &afe, .port = &ports[0], .dev = &child, .opcode = AFE_PORT_CMD_DEVICE_START },
        { .afe = &afe, .dev = &child },
        { .afe = &afe, .port = &ports[1], .dev = &child, .opcode = AFE_PORT_CMD_DEVICE_STOP },
    };
    pthread_t threads[3]; mode = 10; attempted = queued_count = 0;
    for (int i = 0; i < 3; i++) assert(!pthread_create(&threads[i], NULL, request_thread, &calls[i]));
    pthread_mutex_lock(&transport_lock);
    while (attempted != 3) pthread_cond_wait(&transport_cond, &transport_lock);
    pthread_mutex_unlock(&transport_lock);
    for (int i = 0; i < 3; i++) {
        pthread_mutex_lock(&transport_lock);
        while (queued_count <= i) pthread_cond_wait(&transport_cond, &transport_lock);
        assert(queued_count == i + 1); /* only one transaction can reach the transport */
        struct apr_hdr request = queued[i];
        pthread_mutex_unlock(&transport_lock);
        if (request.opcode == AFE_CMD_REMOTE_LPASS_CORE_HW_VOTE_REQUEST)
            vote_response(&apr, &request, 0xabcd);
        else
            basic_response(&apr, &request, request.opcode, 0);
        /* An error duplicate must never replace the successful completion. */
        basic_response(&apr, &request, request.opcode, 3);
    }
    for (int i = 0; i < 3; i++) { assert(!pthread_join(threads[i], NULL)); if (calls[i].ret) return 13; }
    if (calls[1].handle != 0xabcd || afe.waiting || afe.active_port) return 14;
    if (queued[0].token == queued[1].token || queued[1].token == queued[2].token) return 15;
    basic_response(&apr, &queued[0], queued[0].opcode, 3); /* closed slot stays closed */
    return 0;
}
'''
    # The transport queues RX; rpmsg_trysend cannot call the consumer while
    # response_lock is held. Keep the threaded mode's independent IRQ producer.
    shim = shim.replace(
        '#define spin_unlock_irqrestore(lock, flags) ((void)(flags), (void)pthread_mutex_unlock(&(lock)->mutex))',
        'static void deliver_packet_responses(void);\n'
        '#define spin_unlock_irqrestore(lock, flags) do { (void)(flags); '
        'pthread_mutex_unlock(&(lock)->mutex); deliver_packet_responses(); } while (0)')
    transport = transport.replace('static int apr_send_pkt(', 'static int deliver_packet(')
    transport += r'''
static _Thread_local struct apr_hdr pending_packet;
static _Thread_local struct apr_device *pending_apr;
static _Thread_local bool packet_pending, delivering_packet;
static int apr_send_pkt(struct apr_device *apr, struct apr_pkt *pkt)
{
    assert(!packet_pending);
    pending_packet = pkt->hdr; pending_apr = apr; packet_pending = true;
    return 0;
}
static void deliver_packet_responses(void)
{
    if (!packet_pending || delivering_packet) return;
    struct apr_pkt packet = { .hdr = pending_packet };
    packet_pending = false; delivering_packet = true;
    assert(!deliver_packet(pending_apr, &packet));
    delivering_packet = false;
}
'''
    body = shim + structs + callback + transport + helper + vote + unvote + main
    run_c("AFE unique tokens reject stale/foreign/duplicate IRQ replies and serialize port/global callers", body)
    mutant = callback.replace(' || hdr->token != afe->token', '')
    run_c("AFE late response from a previous transaction", shim + structs + mutant + transport + helper + vote + unvote + main, assertion='!READ_ONCE(afe->completed)')
    mutant = callback.replace('\tif (afe->completed)\n\t\tgoto out;\n', '')
    assert mutant != callback
    run_c("AFE duplicate response overwrites first completion", shim + structs + mutant + transport + helper + vote + unvote + main, assertion='!afe->active_port || !afe->active_port->result.status')
    mutant = helper.replace('\tafe->active_port = NULL;', '')
    run_c("AFE stale port ownership after transaction close", shim + structs + callback + transport + mutant + vote + unvote + main, assertion='!afe->waiting && !afe->active_port')


def afe_port_lifetime():
    source = (ROOT / "sound/soc/qcom/qdsp6/q6afe.c").read_text()
    kref = (ROOT / "include/linux/kref.h").read_text()
    refs = "\n".join(function(kref, name) for name in
                     ["kref_init", "kref_get", "kref_get_unless_zero", "kref_put"])
    funcs = "\n".join(function(source, name) for name in
                      ["q6afe_port_free", "q6afe_find_port", "q6afe_port_put"])
    get = function(source, "q6afe_port_get_from_id")
    defines = "\n".join(line for line in source.replace("\\\n", "").splitlines()
                        if re.match(r"#define\s+AFE_(?:PORT_ID|PARAM_ID)_[A-Z0-9_]+\s+", line))
    shim = COMMON + r'''
#include <pthread.h>
#include <stddef.h>
#include <stdatomic.h>
#define __must_check
struct kref { atomic_uint refcount; };
static void refcount_set(atomic_uint *ref, unsigned int value) { atomic_store(ref, value); }
static void refcount_inc(atomic_uint *ref)
{ atomic_fetch_add(ref, 1); }
static int refcount_inc_not_zero(atomic_uint *ref)
{
    unsigned int value = atomic_load(ref);
    while (value && !atomic_compare_exchange_weak(ref, &value, value + 1)) { }
    return !!value;
}
static int refcount_dec_and_test(atomic_uint *ref)
{ unsigned int value = atomic_fetch_sub(ref, 1); assert(value); return value == 1; }
struct list_head { struct list_head *next, *prev; };
typedef struct { pthread_mutex_t mutex; } spinlock_t;
struct mutex { pthread_mutex_t mutex; };
struct q6afe { struct list_head port_list; spinlock_t port_list_lock; struct mutex lock;
    bool closing, stopping; };
#define READ_ONCE(x) (x)
struct q6afe_port { int token; struct kref refcount; struct q6afe *afe;
                    struct list_head node; void *scfg; int id, cfg_type, wait; };
#define container_of(ptr, type, member) ((type *)((char *)(ptr) - offsetof(type, member)))
static pthread_mutex_t gate_lock = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t gate_cond = PTHREAD_COND_INITIALIZER;
static bool gate_lookup, lookup_locked, destructor_pending;
static _Thread_local bool releasing;
static int frees, allocations, get_lock_attempts;
static bool creation_gate, allocation_fail;
struct held_guard { pthread_mutex_t *mutex; };
static struct held_guard guard_acquire_spinlock_irqsave(spinlock_t *lock)
{
    if (releasing) {
        /* Last kref_put already reached zero, before the destructor can unlink. */
        pthread_mutex_lock(&gate_lock); destructor_pending = true;
        pthread_cond_broadcast(&gate_cond); pthread_mutex_unlock(&gate_lock);
    }
    pthread_mutex_lock(&lock->mutex);
    return (struct held_guard){&lock->mutex};
}
static struct held_guard guard_acquire_mutex(struct mutex *lock)
{
    pthread_mutex_lock(&gate_lock); get_lock_attempts++;
    pthread_cond_broadcast(&gate_cond); pthread_mutex_unlock(&gate_lock);
    pthread_mutex_lock(&lock->mutex);
    return (struct held_guard){&lock->mutex};
}
static void guard_release(struct held_guard *guard)
{ if (guard->mutex) { pthread_mutex_unlock(guard->mutex); guard->mutex = NULL; } }
#define guard(name) struct held_guard __attribute__((cleanup(guard_release))) held = guard_acquire_##name
#define scoped_guard(name, lockptr) \
    for (struct held_guard __attribute__((cleanup(guard_release))) held = guard_acquire_##name(lockptr); \
         held.mutex; guard_release(&held))
static void before_scan(void)
{
    if (!gate_lookup) return;
    pthread_mutex_lock(&gate_lock); lookup_locked = true;
    pthread_cond_broadcast(&gate_cond);
    while (!destructor_pending) pthread_cond_wait(&gate_cond, &gate_lock);
    pthread_mutex_unlock(&gate_lock);
}
#define list_for_each_entry(pos, head, member) \
    for (before_scan(), pos = container_of((head)->next, __typeof__(*pos), member); \
         &(pos)->member != (head); pos = container_of((pos)->member.next, __typeof__(*pos), member))
static void list_del(struct list_head *node)
{ node->next->prev = node->prev; node->prev->next = node->next; }
static void list_add_tail(struct list_head *node, struct list_head *head)
{ node->prev = head->prev; node->next = head; head->prev->next = node; head->prev = node; }
static void kfree(void *ptr) { if (ptr) { frees++; free(ptr); } }
struct device { struct device *parent; void *data; };
static void *dev_get_drvdata(struct device *dev) { return dev->data; }
#define dev_err(...) ((void)0)
#define ERR_PTR(error) ((void *)(intptr_t)(error))
#define GFP_KERNEL 0
#define AFE_PORT_MAX 8
#define init_waitqueue_head(wait) (*(wait) = 1)
static void *test_allocate(size_t size)
{
    if (allocation_fail) return NULL;
    pthread_mutex_lock(&gate_lock); allocations++;
    pthread_cond_broadcast(&gate_cond);
    /* With the old code both callers must miss lookup before either publishes. */
    while (creation_gate && get_lock_attempts < 2 && allocations < 2)
        pthread_cond_wait(&gate_cond, &gate_lock);
    pthread_mutex_unlock(&gate_lock);
    return calloc(1, size);
}
#define kzalloc_obj(object, flags) ((void)(flags), test_allocate(sizeof(object)))
'''
    maps = r'''
static const struct { int port_id; } port_maps[AFE_PORT_MAX] = {
    [7] = {AFE_PORT_ID_USB_RX},
};
'''
    main = r'''
static struct q6afe_port *make_port(struct q6afe *afe, int token)
{
    struct q6afe_port *port = calloc(1, sizeof(*port)); assert(port);
    port->afe = afe; port->token = token; atomic_init(&port->refcount.refcount, 1);
    struct list_head *head = &afe->port_list;
    port->node.prev = head->prev; port->node.next = head;
    head->prev->next = &port->node; head->prev = &port->node;
    return port;
}
static void *last_put_thread(void *ptr)
{
    pthread_mutex_lock(&gate_lock);
    while (!lookup_locked) pthread_cond_wait(&gate_cond, &gate_lock);
    pthread_mutex_unlock(&gate_lock);
    releasing = true; q6afe_port_put(ptr); return NULL;
}
struct get_call { struct device *dev; struct q6afe_port *port; };
static void *get_thread(void *ptr)
{ struct get_call *call = ptr; call->port = q6afe_port_get_from_id(call->dev, 7); return NULL; }
int main(void)
{
    struct q6afe afe = { .port_list_lock.mutex = PTHREAD_MUTEX_INITIALIZER,
                        .lock.mutex = PTHREAD_MUTEX_INITIALIZER };
    afe.port_list.next = afe.port_list.prev = &afe.port_list;
    struct q6afe_port *live = make_port(&afe, 5);
    if (q6afe_find_port(&afe, 4)) return 1;
    struct q6afe_port *found = q6afe_find_port(&afe, 5);
    if (found != live || atomic_load(&live->refcount.refcount) != 2) return 2;
    q6afe_port_put(found); q6afe_port_put(live);
    if (frees != 1 || afe.port_list.next != &afe.port_list) return 3;
    for (int successor = 0; successor < 2; successor++) {
        struct q6afe_port *dying = make_port(&afe, 7);
        live = successor ? make_port(&afe, 7) : NULL;
        gate_lookup = true; lookup_locked = destructor_pending = false;
        pthread_t thread; assert(!pthread_create(&thread, NULL, last_put_thread, dying));
        /* find holds port_list_lock while last put hits zero and waits to unlink. */
        found = q6afe_find_port(&afe, 7);
        assert(!pthread_join(thread, NULL)); gate_lookup = false;
        assert(found == live);
        if (live) {
            if (atomic_load(&live->refcount.refcount) != 2) return 5;
            q6afe_port_put(found); q6afe_port_put(live);
        }
        if (afe.port_list.next != &afe.port_list) return 6;
    }
    if (frees != 4) return 7;
    struct device parent = { .data = &afe }, child = { .parent = &parent };
    if (q6afe_port_get_from_id(&child, -1) != ERR_PTR(-EINVAL) ||
        q6afe_port_get_from_id(&child, AFE_PORT_MAX) != ERR_PTR(-EINVAL) ||
        q6afe_port_get_from_id(&child, 0) != ERR_PTR(-EINVAL)) return 8;
    allocation_fail = true;
    if (q6afe_port_get_from_id(&child, 7) != ERR_PTR(-ENOMEM)) return 9;
    allocation_fail = false; allocations = get_lock_attempts = 0; creation_gate = true;
    struct get_call calls[2] = { {&child, NULL}, {&child, NULL} };
    pthread_t threads[2];
    for (int i = 0; i < 2; i++) assert(!pthread_create(&threads[i], NULL, get_thread, &calls[i]));
    for (int i = 0; i < 2; i++) assert(!pthread_join(threads[i], NULL));
    creation_gate = false;
    assert(allocations == 1 && calls[0].port == calls[1].port);
    live = calls[0].port;
    if (live->token != 7 || live->id != AFE_PORT_ID_USB_RX ||
        live->cfg_type != AFE_PARAM_ID_USB_AUDIO_CONFIG ||
        atomic_load(&live->refcount.refcount) != 2) return 11;
    q6afe_port_put(calls[0].port); q6afe_port_put(calls[1].port);
    return frees == 5 && afe.port_list.next == &afe.port_list ? 0 : 12;
}
'''
    body = shim + defines + maps + refs + funcs + get + main
    run_c("AFE port lookup skips retiring objects and atomically reuses concurrent opens", body)
    mutant = funcs.replace("kref_get_unless_zero(&p->refcount)",
                           "(kref_get(&p->refcount), true)")
    run_c("AFE old port lookup resurrects a retiring reference", shim + defines + maps + refs + mutant + get + main, assertion='found == live')
    mutant = get.replace("\tguard(mutex)(&afe->lock);", "")
    run_c("AFE concurrent opens publish duplicate ports", shim + defines + maps + refs + funcs + mutant + main, assertion='allocations == 1 && calls[0].port == calls[1].port')


def tfa_params_retry():
    source = (ROOT / "sound/soc/codecs/tfa9874.c").read_text()
    regs = "\n".join(re.findall(r"^#define TFA9874_(?:AUDIO_CTR|TDM_CONFIG)[^\n]*",
                                source, re.M))
    funcs = "".join(function(source, name) for name in (
        "tfa9874_find_sample_rate", "tfa9874_set_tdm_bitwidth",
        "tfa9874_set_fmt", "tfa9874_hw_params"))
    shim = COMMON + r'''
#define BIT(n) (1U << (n))
#define GENMASK(h, l) ((BIT((h) + 1) - 1) & ~(BIT(l) - 1))
#define FIELD_PREP(mask, val) ((val) << __builtin_ctz(mask))
#define READ_ONCE(x) (x)
#define SND_SOC_DAIFMT_CLOCK_PROVIDER_MASK 0xf00
#define SND_SOC_DAIFMT_CBC_CFC 0x100
#define SND_SOC_DAIFMT_INV_MASK 0xf0
#define SND_SOC_DAIFMT_NB_NF 0
#define SND_SOC_DAIFMT_IB_NF 0x10
#define SND_SOC_DAIFMT_FORMAT_MASK 0xf
#define SND_SOC_DAIFMT_I2S 1
#define SND_SOC_DAIFMT_LEFT_J 2
struct regmap {
    unsigned int cache[64], hw[64], writes[64];
    int fail_reg;
};
struct tfa9874 { struct regmap *regmap; bool ready; };
struct snd_soc_component { struct tfa9874 *data; };
struct snd_soc_dai { struct snd_soc_component *component; };
struct snd_pcm_substream;
struct snd_pcm_hw_params { unsigned int width, channels, rate; };
#define params_width(p) ((p)->width)
#define params_channels(p) ((p)->channels)
#define params_rate(p) ((p)->rate)
#define snd_soc_component_get_drvdata(c) ((c)->data)

static int update(struct regmap *map, unsigned int reg, unsigned int mask,
                  unsigned int val, bool force)
{
    unsigned int next = (map->cache[reg] & ~mask) | (val & mask);

    if (!force && next == map->cache[reg])
        return 0;
    map->cache[reg] = next;
    map->writes[reg]++;
    if (map->fail_reg == reg) {
        map->fail_reg = -1;
        return -EIO;
    }
    map->hw[reg] = next;
    return 0;
}

static int snd_soc_component_update_bits(struct snd_soc_component *component,
                                         unsigned int reg, unsigned int mask,
                                         unsigned int val)
{
    return update(component->data->regmap, reg, mask, val, false);
}

static int regmap_write_bits(struct regmap *map, unsigned int reg,
                             unsigned int mask, unsigned int val)
{
    return update(map, reg, mask, val, true);
}

/* A dirty sync can skip registers whose cached value is the reset default. */
static int regcache_sync(struct regmap *map) { return 0; }
static void regcache_mark_dirty(struct regmap *map) { }
'''
    main = r'''
int main(void)
{
    const unsigned int regs[] = {
        TFA9874_AUDIO_CTR, TFA9874_TDM_CONFIG0,
        TFA9874_TDM_CONFIG1, TFA9874_TDM_CONFIG2,
    };
    const unsigned int expected[] = { 0x8008, 0x10, 0x80f1, 0x803c };
    const unsigned int initial[] = { 0x8001, 0x1010, 0x8000, 0x8000 };
    struct snd_pcm_hw_params params = { .width = 16, .channels = 2, .rate = 48000 };
    struct regmap map;
    struct tfa9874 amp = { .regmap = &map, .ready = true };
    struct snd_soc_component component = { .data = &amp };
    struct snd_soc_dai dai = { .component = &component };

    for (unsigned int i = 0; i < ARRAY_SIZE(regs); i++) {
        memset(&map, 0, sizeof(map));
        for (unsigned int j = 0; j < ARRAY_SIZE(regs); j++)
            map.hw[regs[j]] = map.cache[regs[j]] = initial[j];
        map.fail_reg = regs[i];
        assert(tfa9874_hw_params(NULL, &params, &dai) == -EIO);
        assert(map.cache[regs[i]] == expected[i]);
        assert(map.hw[regs[i]] == initial[i]);
        assert(!tfa9874_hw_params(NULL, &params, &dai));
        if (map.writes[regs[i]] != 2 || map.hw[regs[i]] != expected[i])
            return 1;
        for (unsigned int j = 0; j < ARRAY_SIZE(regs); j++)
            assert(map.hw[regs[j]] == expected[j]);
    }

    memset(&map, 0, sizeof(map));
    map.hw[TFA9874_TDM_CONFIG0] = map.cache[TFA9874_TDM_CONFIG0] =
        TFA9874_TDM_CONFIG0_TDMCLINV;
    map.fail_reg = TFA9874_TDM_CONFIG0;
    assert(tfa9874_set_fmt(&dai, SND_SOC_DAIFMT_CBC_CFC | SND_SOC_DAIFMT_LEFT_J) == -EIO);
    assert(!map.cache[TFA9874_TDM_CONFIG0]);
    assert(!tfa9874_set_fmt(&dai, SND_SOC_DAIFMT_CBC_CFC | SND_SOC_DAIFMT_LEFT_J));
    assert(map.writes[TFA9874_TDM_CONFIG0] == 2 && !map.hw[TFA9874_TDM_CONFIG0]);
    return 0;
}
'''
    run_c("TFA9874 retries failed parameter writes through the bus", shim + regs + funcs + main)


def asm_adm_reply_bounds():
    qdsp = ROOT / "sound/soc/qcom/qdsp6"
    asm = (qdsp / "q6asm.c").read_text()
    adm = (qdsp / "q6adm.c").read_text()
    headers = (qdsp / "q6asm.h").read_text()
    defs = "\n".join(re.findall(r"^#define (?:ASM_\w+|ADM_\w+|INVALID_COPP_ID)\s+[^\n]+",
                                asm + headers + adm, re.M))
    structs = "\n".join(re.findall(
        r"^struct (?:asm_data_cmd_\w+_done|audio_buffer|audio_port_data) \{.*?^\};",
        asm, re.M | re.S))
    funcs = function(asm, "q6asm_stream_callback") + function(asm, "q6asm_srvc_callback")
    funcs += function(adm, "q6adm_callback")
    shim = COMMON + r'''
#define GENMASK(h, l) (((1U << ((h) + 1)) - 1) & ~((1U << (l)) - 1))
#define APR_BASIC_RSP_RESULT 0x110e8
#define ADSP_EBADPARAM 2
#define SNDRV_PCM_STREAM_PLAYBACK 0
#define SNDRV_PCM_STREAM_CAPTURE 1
#define AFE_MAX_PORTS 128
#define MAX_COPPS_PER_PORT 8
#define __packed __attribute__((packed))
#define guard(x) (void)
#define dev_err(...) ((void)0)
static void dev_dbg(void *dev, const char *fmt, ...) { }
typedef uint32_t u32;
typedef uint16_t u16;
typedef uint64_t phys_addr_t;
typedef int atomic_t;
#define atomic_set(p, value) (*(p) = (value))
#define upper_32_bits(x) ((u32)((x) >> 32))
#define lower_32_bits(x) ((u32)(x))
struct apr_hdr { u32 opcode, token; u16 dest_port; };
struct apr_resp_pkt { struct apr_hdr hdr; void *payload; int payload_size; };
struct aprv2_ibasic_rsp_result_t { u32 opcode, status; };
struct device { struct device *parent; void *data; };
struct apr_device { struct device dev; };
#define dev_get_drvdata(dev) ((dev)->data)
#define wake_up(wait) (++*(wait))
#define kref_put(ref, release) (--*(ref))
'''
    state = r'''
struct q6asm;
struct audio_client {
    struct audio_port_data port[2];
    int refcount, cmd_wait, lock, io_mode;
    struct device *dev;
    struct aprv2_ibasic_rsp_result_t result;
    void (*cb)(u32, u32, void *, void *);
    void *priv;
};
struct q6asm { struct audio_client *client; int mem_wait; };
static struct audio_client *q6asm_get_audio_client(struct q6asm *a, int session)
{
    if (session != 1) return NULL;
    a->client->refcount++;
    return a->client;
}
struct q6copp { int afe_port, copp_idx, id, wait, refcount; struct aprv2_ibasic_rsp_result_t result; };
struct q6adm { struct q6copp *copps_list; int matrix_map_wait; struct aprv2_ibasic_rsp_result_t result; };
#define list_for_each_entry(c, head, field) for ((c) = *(head); (c); (c) = NULL)
static struct q6copp *q6adm_find_copp(struct q6adm *a, int port, int index)
{
    if (port != a->copps_list->afe_port || index != a->copps_list->copp_idx)
        return NULL;
    a->copps_list->refcount++;
    return a->copps_list;
}
static int events;
static u32 event;
static void notify(u32 opcode, u32 token, void *payload, void *priv)
{
    events++;
    event = opcode;
}
'''
    main = r'''
int main(void)
{
    struct audio_buffer ring[2] = { { .phys = 0x100000010 }, { .phys = 0x100000020 } };
    struct audio_client client = { .io_mode = ASM_SYNC_IO_MODE, .cb = notify };
    struct q6asm asm_driver = { .client = &client };
    struct apr_device asm_dev = { .dev.data = &asm_driver };
    struct device asm_child = { .parent = &asm_dev.dev };
    struct q6copp copp = { .afe_port = 1, .copp_idx = 2 };
    struct q6adm adm_driver = { .copps_list = &copp };
    struct apr_device adm_dev = { .dev.data = &adm_driver };
    u32 basic[] = { ASM_SESSION_CMD_RUN_V2, 0 };
    u32 write[] = { 0x10, 1, 0x1234, 0 };
    u32 read[] = { 0, 0x10, 1, 0x1234, 0, 0, 0, 0, 0, 0 };
    u32 handle = 0x1234;
    u32 open[] = { 0, 0x12 };
    struct apr_resp_pkt pkt = { .hdr.dest_port = 0x101 };

    client.dev = &asm_child;
    client.port[0].buf = client.port[1].buf = ring;
    client.port[0].num_periods = client.port[1].num_periods = 1;

    pkt.hdr.opcode = ASM_DATA_EVENT_RENDERED_EOS;
    assert(!q6asm_srvc_callback(&asm_dev, &pkt));
    assert(events == 1 && event == ASM_CLIENT_EVENT_CMD_EOS_DONE);
    pkt.hdr.opcode = APR_BASIC_RSP_RESULT;
    pkt.payload = basic;
    pkt.payload_size = sizeof(basic) - 1;
    if (q6asm_srvc_callback(&asm_dev, &pkt) != -EPROTO || events != 1 || client.cmd_wait)
        return 1;
    pkt.payload = NULL;
    pkt.payload_size = 0;
    assert(q6asm_srvc_callback(&asm_dev, &pkt) == -EPROTO);
    pkt.payload = basic;
    pkt.payload_size = sizeof(basic);
    assert(!q6asm_srvc_callback(&asm_dev, &pkt));
    assert(events == 2 && client.cmd_wait == 1);

    pkt.hdr.opcode = ASM_DATA_EVENT_WRITE_DONE_V2;
    pkt.hdr.token = 3U << 16;
    pkt.payload = write;
    pkt.payload_size = 7;
    assert(q6asm_srvc_callback(&asm_dev, &pkt) == -EPROTO);
    pkt.payload_size = sizeof(write);
    pkt.hdr.token++;
    assert(q6asm_srvc_callback(&asm_dev, &pkt) == -EINVAL);
    assert(events == 2 && client.port[0].hw_ptr == 0);
    pkt.hdr.token--;
    assert(!q6asm_srvc_callback(&asm_dev, &pkt));
    assert(events == 3 && client.port[0].hw_ptr == 1);

    pkt.hdr.opcode = ASM_DATA_EVENT_READ_DONE_V2;
    pkt.hdr.token = 0;
    pkt.payload = read;
    pkt.payload_size = 11;
    assert(q6asm_srvc_callback(&asm_dev, &pkt) == -EPROTO);
    pkt.payload_size = sizeof(read);
    pkt.hdr.token = 1;
    assert(q6asm_srvc_callback(&asm_dev, &pkt) == -EINVAL);
    pkt.hdr.token = 0;
    read[1] = 0x20;
    assert(q6asm_srvc_callback(&asm_dev, &pkt) == -EINVAL);
    assert(events == 3 && client.port[1].hw_ptr == 0);
    read[1] = 0x10;
    assert(!q6asm_srvc_callback(&asm_dev, &pkt));
    assert(events == 4 && client.port[1].hw_ptr == 1);

    pkt.hdr.opcode = ASM_CMDRSP_SHARED_MEM_MAP_REGIONS;
    pkt.hdr.dest_port = 0;
    pkt.hdr.token = 0x102;
    pkt.payload = &handle;
    pkt.payload_size = sizeof(handle);
    assert(q6asm_srvc_callback(&asm_dev, &pkt) == -EINVAL);
    pkt.hdr.token = 0x101;
    pkt.payload_size--;
    assert(q6asm_srvc_callback(&asm_dev, &pkt) == -EPROTO);
    assert(asm_driver.mem_wait == 0 && client.port[1].mem_map_handle == 0);
    pkt.payload_size++;
    assert(!q6asm_srvc_callback(&asm_dev, &pkt));
    assert(asm_driver.mem_wait == 1 && client.port[1].mem_map_handle == handle);
    pkt.hdr.opcode = ASM_CMD_SHARED_MEM_UNMAP_REGIONS;
    pkt.payload = NULL;
    pkt.payload_size = 0;
    assert(!q6asm_srvc_callback(&asm_dev, &pkt));
    assert(asm_driver.mem_wait == 2 && !client.port[1].mem_map_handle && !client.refcount);

    pkt.hdr.opcode = ADM_CMDRSP_DEVICE_OPEN_V5;
    pkt.hdr.token = (1U << 16) | 2;
    pkt.payload = open;
    pkt.payload_size = sizeof(open) - 1;
    assert(q6adm_callback(&adm_dev, &pkt) == -EPROTO);
    pkt.payload_size++;
    pkt.hdr.token |= 1U << 8;
    assert(!q6adm_callback(&adm_dev, &pkt) && !copp.wait);
    pkt.hdr.token ^= 1U << 8;
    assert(!q6adm_callback(&adm_dev, &pkt) && copp.wait == 1 && copp.id == 0x12);
    pkt.hdr.opcode = APR_BASIC_RSP_RESULT;
    pkt.hdr.token = 0;
    basic[0] = ADM_CMD_MATRIX_MAP_ROUTINGS_V5;
    pkt.payload = basic;
    pkt.payload_size = sizeof(basic) - 1;
    assert(q6adm_callback(&adm_dev, &pkt) == -EPROTO && !adm_driver.matrix_map_wait);
    pkt.payload_size++;
    assert(!q6adm_callback(&adm_dev, &pkt) && adm_driver.matrix_map_wait == 1);
    return 0;
}
'''
    run_c("ASM and ADM validate replies before state updates and preserve EOS",
          shim + defs + "\n" + structs + state + funcs + main,
          cflags=("-fsanitize=address,undefined", "-fno-pie", "-no-pie"))


def core_service_checks():
    core_version_diagnostics(afe_service_readiness())


def afe_protocol_checks():
    afe_transaction_isolation(afe_vote_protocol())


if __name__ == "__main__":
    # Keep independent modules running after a failure; no missing entry is a SKIP.
    checks = (gpu_cleanup, gpu_regulators, panel_recovery, afe_clock_errors,
              afe_mi2s_startup_errors, apr_receive_boundaries, core_service_checks,
              afe_protocol_checks, afe_port_lifetime, afe_remove_lifecycle,
              va_clock_lifecycle, va_teardown_order, tfa_cache_contract,
              tfa_teardown_order, tfa_params_retry, asm_adm_reply_bounds)
    suite = unittest.TestSuite(unittest.FunctionTestCase(check, description=check.__name__)
                               for check in checks)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    failures = len(result.failures) + len(result.errors)
    print(f"GATE pass={result.testsRun - failures - len(result.skipped)} "
          f"fail={failures} skip={len(result.skipped)}")
    raise SystemExit(0 if result.wasSuccessful() else 1)
