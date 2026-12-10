#!/usr/bin/env python3
"""Fault injection against the actual transport/DMA driver functions."""
from pathlib import Path
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[2]


def run_command(args, *, timeout=15, check=False, input=None,
                capture_output=False, **kwargs):
    """Bound a host stage and clean up its entire process group on timeout."""
    if capture_output:
        kwargs.update(stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if input is not None:
        kwargs["stdin"] = subprocess.PIPE
    with subprocess.Popen(args, start_new_session=True, **kwargs) as process:
        try:
            stdout, stderr = process.communicate(input, timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                stdout, stderr = process.communicate(timeout=1)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                stdout, stderr = process.communicate()
            error = subprocess.TimeoutExpired(args, timeout, output=stdout, stderr=stderr)
            error.add_note(f"stage output: {stdout!r}\nstage stderr: {stderr!r}")
            raise error
        finally:
            # A compiler/fixture must not leave descendants behind on any exit.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        result = subprocess.CompletedProcess(args, process.returncode, stdout, stderr)
        if check:
            try:
                result.check_returncode()
            except subprocess.CalledProcessError as error:
                if stdout or stderr:
                    error.add_note(f"stage output: {stdout!r}\nstage stderr: {stderr!r}")
                raise
        return result


def run_fixture(exe, *args, assertion=None, status=None, marker=None, timeout=15,
                capture_output=False):
    if assertion is None and status is None:
        return run_command([str(exe), *args], check=True, timeout=timeout,
                           capture_output=capture_output, text=capture_output)
    result = run_command([str(exe), *args], timeout=timeout, capture_output=True, text=True,
                         env=dict(os.environ, LC_ALL="C"))
    if assertion is not None:
        expected = f"Assertion `{assertion}' failed."
        matched = result.returncode == -signal.SIGABRT and expected in result.stderr
    else:
        expected = f"status {status} with marker {marker!r}"
        matched = result.returncode == status and marker in result.stderr.splitlines()
    if not matched:
        raise AssertionError(f"{exe}: expected {expected}, got {result.returncode}\n"
                             f"{result.stdout}{result.stderr}")
    return result


BOUNDED_PTHREAD = r'''
#define _GNU_SOURCE
#include <pthread.h>
#include <semaphore.h>
#include <time.h>
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
static struct timespec deadline(void) {
    struct timespec ts;
    if (clock_gettime(CLOCK_REALTIME, &ts)) abort();
    ts.tv_sec += 2; return ts;
}
static int checked_sem_wait(sem_t *sem, const char *file, int line) {
    struct timespec ts = deadline(); int ret;
    do { ret = sem_timedwait(sem, &ts); } while (ret && errno == EINTR);
    if (ret) { fprintf(stderr, "FAIL sem_wait %s:%d errno=%d\n", file, line, errno); exit(124); }
    return 0;
}
static int checked_join(pthread_t thread, void **value, const char *file, int line) {
    struct timespec ts = deadline(); int ret = pthread_timedjoin_np(thread, value, &ts);
    if (ret) { fprintf(stderr, "FAIL pthread_join %s:%d errno=%d\n", file, line, ret); exit(124); }
    return 0;
}
static int checked_create(pthread_t *thread, const pthread_attr_t *attr,
                          void *(*fn)(void *), void *arg) {
    int ret = pthread_create(thread, attr, fn, arg);
    if (ret) { fprintf(stderr, "FAIL pthread_create errno=%d\n", ret); exit(125); }
    return 0;
}
#define sem_wait(s) checked_sem_wait(s, __FILE__, __LINE__)
#define pthread_join(t,v) checked_join(t, v, __FILE__, __LINE__)
#define pthread_create(t,a,f,p) checked_create(t,a,f,p)
'''


def function(path, name, static=True):
    source = (ROOT / path).read_text()
    match = re.search(r"^" + ("static " if static else "") +
                      r"[\w *\t\n]+?\b" + re.escape(name) + r"\([^;{}]*\)\s*\{", source, re.M)
    if not match:
        raise ValueError(f"production function definition missing: {path}:{name}")
    start = match.start()
    opening = source.index("{", start)
    depth, end = 1, opening + 1
    while depth:
        depth += (source[end] == "{") - (source[end] == "}")
        end += 1
    return source[start:end]


def run_c(source, *, pthread=False, assertion=None):
    with tempfile.TemporaryDirectory(prefix="lmi-rest-") as tmp:
        src, exe = Path(tmp) / "test.c", Path(tmp) / "test"
        src.write_text((BOUNDED_PTHREAD if pthread else "") + source)
        run_command(["cc", "-std=gnu11", "-Wall", "-Werror",
                        "-Wno-unused-function",
                        "-Wno-unused-variable", "-Wno-sign-compare",
                        *(["-pthread"] if pthread else []),
                        str(src), "-o", str(exe)], check=True, timeout=60)
        run_fixture(exe, assertion=assertion)


COMMON = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <errno.h>
typedef uint8_t u8;
typedef uint32_t u32;
#define dev_dbg(...) ((void)0)
#define dev_vdbg(...) ((void)0)
#define dev_err(...) ((void)0)
#define dev_err_ratelimited(...) ((void)0)
'''

PD = r'''
#define spin_lock_irqsave(lock, flags) assert(!(*(lock))++)
#define spin_unlock_irqrestore(lock, flags) assert((*(lock))-- == 1)
#define USB_PDPHY_RX_SIZE_REG 0x48
#define USB_PDPHY_RX_STATUS_REG 0x4a
#define USB_PDPHY_RX_ACKNOWLEDGE_REG 0x4b
#define PDPHY_RX_ACK_MAX_ATTEMPTS 3
#define USB_PDPHY_RX_BUFFER_REG 0x80
#define RX_FRAME_TYPE 7
enum tcpm_transmit_type { TCPC_TX_SOP };
#define USB_PDPHY_TX_CONTROL_REG 0x44
#define USB_PDPHY_TX_SIZE_REG 0x42
#define USB_PDPHY_TX_BUFFER_HDR_REG 0x60
#define USB_PDPHY_TX_BUFFER_DATA_REG 0x62
#define TX_CONTROL_FRAME_TYPE(n) ((n) << 2)
#define TX_CONTROL_RETRY_COUNT(n) ((n) << 5)
#define TX_CONTROL_SEND_MSG 1
#define PD_REV30 2
#define pd_header_rev(h) (((h) >> 6) & 3)
struct device {};
struct pd_message { uint16_t header; uint32_t payload[7]; } __attribute__((packed));
struct pmic_typec_pdphy {
    struct device *dev; void *regmap, *tcpm_port; unsigned base;
    int lock; bool pd_rx_enabled;
};
struct pmic_typec { struct pmic_typec_pdphy *pmic_typec_pdphy; };
struct tcpc_dev { struct pmic_typec *tcpm; };
#define tcpc_to_tcpm(p) ((p)->tcpm)
#define pd_header_cnt_le(h) (((h) >> 12) & 7)
static unsigned ack, reads, writes, delivered, fail_read, ack_failures, recoveries;
static unsigned rx_size=1, tx_control;
static bool fail_write;
static int regmap_write(void *map, unsigned reg, unsigned value) {
    if (reg != USB_PDPHY_RX_ACKNOWLEDGE_REG) {
        assert(reg == USB_PDPHY_TX_CONTROL_REG || reg == USB_PDPHY_TX_SIZE_REG);
        if (reg == USB_PDPHY_TX_CONTROL_REG) tx_control = value;
        return 0;
    }
    writes++;
    if (fail_write) return -EIO;
    if (ack_failures) { ack_failures--; return -EIO; }
    ack = value; return 0;
}
static int regmap_read(void *map, unsigned reg, unsigned *value) {
    reads++;
    if (reg == fail_read) return -EIO;
    switch (reg) {
    case USB_PDPHY_RX_SIZE_REG: *value = rx_size; break;
    case USB_PDPHY_RX_ACKNOWLEDGE_REG: *value = ack; break;
    case USB_PDPHY_TX_CONTROL_REG: *value = tx_control; break;
    default: *value = 0; break;
    }
    return 0;
}
static int regmap_bulk_read(void *map, unsigned reg, u8 *data, unsigned size) {
    reads++;
    if (reg == fail_read) return -EIO;
    memset(data, 0, size); return 0;
}
static void tcpm_pd_receive(void *port, struct pd_message *msg, int type) { delivered++; }
static void tcpm_port_error_recovery(void *port) {
    assert(port && !((struct pmic_typec_pdphy *)port)->lock);
    recoveries++;
}
static int regmap_bulk_write(void *map, unsigned reg, const void *data, unsigned size) {
    assert(reg == USB_PDPHY_TX_BUFFER_HDR_REG && size == sizeof(uint16_t));
    return 0;
}
'''



GPI = r'''
#include <stdlib.h>
#define MAX_CHANNELS_PER_GPII 2
#define CHAN_TRES 64
#define DEFAULT_IRQ_SETTINGS 0
#define MASK_IEOB_SETTINGS 1
#define QCOM_GPI_UART 2
#define CNTXT_0_CONFIG 0
#define GPII_n_CH_k_CNTXT_0_CHSTATE 0xf
#define FIELD_GET(mask, value) ((value) & (mask))
#define STATE_IGNORE 99
#define CMD_TIMEOUT_MS 250
#define msecs_to_jiffies(n) (n)
#define __iomem
#define IS_CHAN_CMD(c) ((c) < GPI_EV_CMD_ALLOCATE)
#define GPII_n_CH_CMD(op, id) ((op) * 4 + (id))
#define GPII_n_EV_CMD(op, id) ((op) * 4 + 2)
#define write_lock_irq(p) assert(!(*(p))++)
#define write_unlock_irq(p) assert((*(p))-- == 1)
#define mutex_lock(p) assert(!(*(p))++)
#define mutex_unlock(p) assert((*(p))-- == 1)
enum gpi_pm_state { DISABLE_STATE, CONFIG_STATE, PREPARE_HARDWARE, ACTIVE_STATE, PREPARE_TERMINATE, PAUSE_STATE };
enum gpi_cmd { GPI_CH_CMD_ALLOCATE, GPI_CH_CMD_START, GPI_CH_CMD_STOP,
 GPI_CH_CMD_RESET, GPI_CH_CMD_DE_ALLOC, GPI_EV_CMD_ALLOCATE,
 GPI_EV_CMD_DEALLOC, GPI_MAX_CMD };
static const struct { u32 opcode, state; } gpi_cmd_info[] = {
 {0,1}, {1,2}, {2,3}, {3,1}, {4,0}, {5,1}, {6,0}
};
struct gpi_ring { bool configured; };
struct gpi_tre { int dummy; };
union gpi_event { int dummy; };
struct dma_chan {};
struct gpii;
struct virt_dma_chan { int task; bool resources; };
struct gchan { struct virt_dma_chan vc; void *config; struct gpii *gpii; struct dma_chan chan; struct gpi_ring ch_ring;
 enum gpi_pm_state pm_state; u32 protocol, chid;
 bool allocated, started, stopped, resources_allocated;
 void *ch_cmd_reg, *ch_cntxt_base_reg; u32 hw_state; };
struct device { void *of_node; };
struct dma_device {};
struct completion { int done; };
#define READ_ONCE(v) (v)
#define WRITE_ONCE(v, x) ((v) = (x))
struct gpi_dev { struct device *dev; struct completion released; bool removing, retain_region; int ev_factor, max_gpii; u32 gpii_mask;
 struct gpii *gpiis; struct dma_device dma_device; };
struct platform_device { struct device dev; struct gpi_dev *data; };
#define platform_get_drvdata(p) ((p)->data)
#define BIT(i) (1U << (i))
struct gpii { struct gpi_dev *gpi_dev; struct gchan gchan[2]; struct gpi_ring ev_ring;
 enum gpi_pm_state pm_state; int pm_lock, ctrl_lock, ev_task, irq;
 struct completion cmd_completion;
 enum gpi_cmd gpi_cmd; bool ev_allocated, configured_irq, irq_paused, cmd_timed_out;
 u32 cmd_chid, cmd_state, gpii_id; void *ev_cmd_reg, *regs, *ev_cntxt_base_reg; };
#define to_gchan(p) ((struct gchan *)((char *)(p) - __builtin_offsetof(struct gchan, chan)))
static struct gpii *current;
static int steps, fail_at, ring_allocs, fail_ring, fail_irq;
static int trace_cmd[128], trace_ch[128], count[7][3];
static u32 last_ch;
static bool hw_ch[2], hw_ev, allow_live_irq_teardown;
static int irq_depth, irq_enables;
static void (*deliver_control_irq)(struct gpii *g);
static void (*clear_control_irq)(struct gpii *g, void *addr, u32 sources);
static void enable_irq(int irq) { assert(irq_depth == 1); irq_depth--; irq_enables++; }
static void disable_irq(int irq) { assert(!irq_depth); irq_depth++; }
static int irq_syncs;
static void synchronize_irq(int irq) { assert(!current->pm_lock); irq_syncs++; }
static u32 gpi_read_reg(struct gpii *g, void *addr) { return *(u32 *)addr; }
static void reinit_completion(struct completion *p) { p->done = 0; }
static void gpi_write_reg(struct gpii *g, void *addr, u32 cmd) {
 if (addr && clear_control_irq) {
   clear_control_irq(g, addr, cmd);
   return;
 }
 assert(g->pm_lock);
 current = g; last_ch = cmd % 4; int c = g->gpi_cmd;
 trace_cmd[steps] = c; trace_ch[steps] = last_ch; steps++; count[c][last_ch]++;
 if (c == GPI_CH_CMD_ALLOCATE) hw_ch[last_ch] = true;
 if (c == GPI_EV_CMD_ALLOCATE) hw_ev = true;
}
static int wait_for_completion_timeout(struct completion *p, int timeout) {
 assert(!current->pm_lock);
 if (irq_depth || steps == fail_at) return 0;
 if (deliver_control_irq) {
   deliver_control_irq(current);
   return p->done;
 }
 int c = current->gpi_cmd;
 current->cmd_state = gpi_cmd_info[c].state;
 if (IS_CHAN_CMD(c)) current->gchan[last_ch].hw_state = current->cmd_state;
 if (c == GPI_CH_CMD_DE_ALLOC) hw_ch[last_ch] = false;
 if (c == GPI_EV_CMD_DEALLOC) hw_ev = false;
 return 1;
}
static void gpi_free_ring(struct gpi_ring *r, struct gpii *g) {
 assert(r->configured);
 if (r == &g->ev_ring) assert(!hw_ev && !g->configured_irq && g->ev_task == 1);
 else assert(!hw_ch[r == &g->gchan[1].ch_ring]);
 r->configured = false;
}
static inline int gpi_alloc_ring(struct gpi_ring *r, u32 n, u32 size, struct gpii *g) {
 assert(!r->configured); if (++ring_allocs == fail_ring) return -ENOMEM;
 r->configured = true; return 0;
}
static inline int gpi_config_interrupts(struct gpii *g, int a, int b) {
 if (a == MASK_IEOB_SETTINGS) { assert(g->configured_irq && g->pm_lock); return 0; }
 if (fail_irq) return -EIO;
 g->configured_irq = true; g->ev_task = 0; return 0;
}
static void gpi_disable_interrupts(struct gpii *g) {
 if (!allow_live_irq_teardown) assert(!hw_ev && !hw_ch[0] && !hw_ch[1]);
 g->configured_irq = false;
}
static void tasklet_kill(int *p) { *p = 1; }
static void gpi_free_chan_memory(struct gchan *gchan);
static void vchan_synchronize(struct virt_dma_chan *vc);
static void gpi_reset_chan(struct gchan *c);
static int gpi_config_interrupts(struct gpii *g, int settings, int mask);
'''


QCA = r'''
#include <stdlib.h>
#include <pthread.h>
#include <semaphore.h>
#include <stdatomic.h>
typedef uint16_t u16;
#define bt_dev_err(...) ((void)0)
#define ARRAY_SIZE(a) (sizeof(a) / sizeof((a)[0]))
#define GFP_ATOMIC 0
#define IS_ERR(p) ((uintptr_t)(p) >= (uintptr_t)-4095)
#define PTR_ERR(p) ((intptr_t)(p))
#define ERR_PTR(n) ((void *)(intptr_t)(n))
#define hci_skb_pkt_type(p) ((p)->type)
#define hci_skb_expect(p) ((p)->expect)
#define min_t(t,a,b) ((t)(a) < (t)(b) ? (t)(a) : (t)(b))
#define HCI_UART_REGISTERED 0
#define QCA_BAUDRATE_PENDING 1
#define QCA_DROP_VENDOR_EVENT 2
#define test_bit(b,p) (!!(*(p) & (1UL << (b))))
static bool test_and_clear_bit(int b, unsigned long *p) {
 bool v = test_bit(b,p); *p &= ~(1UL << b); return v;
}
struct completion { int done; };
static void complete(struct completion *c) { c->done++; }
struct sk_buff { unsigned len, expect, type; u8 data[256]; };
static int live_skbs;
static struct sk_buff *bt_skb_alloc(int len, int gfp) {
 live_skbs++; return calloc(1, sizeof(struct sk_buff));
}
static void kfree_skb(struct sk_buff *s) { if (s) { live_skbs--; free(s); } }
static unsigned skb_tailroom(struct sk_buff *s) { return sizeof(s->data) - s->len; }
static sem_t in_parser, resume_parser, disabling;
static bool pause_parser;
static _Thread_local bool notify_disable;
static atomic_bool disabled;
static void mutex_lock(pthread_mutex_t *m) {
 if (notify_disable) sem_post(&disabling);
 pthread_mutex_lock(m);
}
static void mutex_unlock(pthread_mutex_t *m) { pthread_mutex_unlock(m); }
static void skb_put_data(struct sk_buff *s, const void *data, int len) {
 if (pause_parser) {
   pause_parser = false; sem_post(&in_parser); sem_wait(&resume_parser);
 }
 memcpy(s->data + s->len, data, len); s->len += len;
}
static u16 get_unaligned_le16(const u8 *p) { return p[0] | (p[1] << 8); }
struct qca_data { struct sk_buff *rx_skb; pthread_mutex_t rx_lock;
 bool rx_enabled; unsigned long flags; int baudrate_status;
 struct completion baudrate_done, drop_ev_comp; };
struct hci_dev {};
struct hci_uart { struct qca_data *priv; unsigned long flags;
 struct hci_dev *hdev; u8 alignment, padding; };
struct h4_recv_pkt { unsigned type, hlen, loff, lsize, maxlen;
 int (*recv)(struct hci_dev *, struct sk_buff *); };
static unsigned events, status;
static int event(struct hci_dev *h, struct sk_buff *s) {
 events++; status = s->data[s->len - 1]; kfree_skb(s); return 0;
}
static const struct h4_recv_pkt qca_recv_pkts[] = { { 4, 2, 1, 1, 255, event } };
'''


class RestFixes(unittest.TestCase):
    def test_gpi_soc_ee_offsets_and_legacy_property(self):
        source = (ROOT / "drivers/dma/qcom/gpi.c").read_text()
        match_struct = source.split("struct gpi_match_data {", 1)[1].split("};", 1)[0]
        match_table = source.split("static const struct gpi_match_data gpi_default_data;", 1)[1]
        match_table = match_table.split("MODULE_DEVICE_TABLE", 1)[0]
        selection = source.split("ret = of_property_read_variable_u32_array", 1)[1]
        selection = "ret = of_property_read_variable_u32_array" + selection.split(
            "\tif (!gpi_reg_layout_valid", 1)[0]
        run_c(COMMON + r'''
#include <errno.h>
typedef uint64_t resource_size_t;
struct gpi_match_data {
''' + match_struct + r'''
};
struct of_device_id { const char *compatible; const struct gpi_match_data *data; };
static const struct gpi_match_data gpi_default_data;
''' + match_table + r'''
struct device { void *of_node; };
struct resource { resource_size_t start; };
static int property_result;
static u32 property_value;
static int of_property_read_variable_u32_array(void *node, const char *name,
                                             u32 *value, int min, int max) {
    assert(!strcmp(name, "qcom,gpi-ee-offset") && min == 1 && max == 1);
    *value = property_value;
    return property_result;
}
#define dev_err_probe(dev, error, message) (error)
static int select_offset(const char *compatible, resource_size_t base) {
    const struct gpi_match_data *match_data = NULL;
    struct device dev = {};
    struct { struct device *dev; } device = { .dev = &dev }, *gpi_dev = &device;
    struct resource resource = { .start = base }, *res = &resource;
    u32 ee_offset;
    int ret;
    for (const struct of_device_id *entry = gpi_of_match; entry->compatible; entry++) {
        if (!strcmp(entry->compatible, compatible))
            match_data = entry->data;
    }
''' + selection + r'''
    return ee_offset;
}
int main(void) {
    property_result = -EINVAL;
    assert(select_offset("qcom,sm8250-gpi-dma", 0xa00000) == 0x6000);
    assert(select_offset("qcom,sm8250-gpi-dma", 0x900000) == 0);
    assert(select_offset("qcom,sm8250-gpi-dma", 0x800000) == 0);
    assert(select_offset("qcom,sm8250-gpi-dma", 0x100a00000ULL) == 0);
    assert(select_offset("qcom,sdm845-gpi-dma", 0xa00000) == 0);
    assert(select_offset("qcom,sm8150-gpi-dma", 0xa00000) == 0);
    assert(select_offset("unmatched", 0xa00000) == 0);
    const char *offset_10000[] = { "qcom,sm6350-gpi-dma", "qcom,sc7280-gpi-dma",
                                 "qcom,sm8350-gpi-dma", "qcom,sm8450-gpi-dma" };
    for (unsigned i = 0; i < sizeof(offset_10000) / sizeof(offset_10000[0]); i++)
        assert(select_offset(offset_10000[i], 0xa00000) == 0x10000);
    property_result = 1;
    property_value = 0;
    assert(select_offset("qcom,sm8250-gpi-dma", 0xa00000) == 0);
    property_value = 0x6000;
    assert(select_offset("qcom,sdm845-gpi-dma", 0xa00000) == 0x6000);
    property_result = -ENODATA;
    assert(select_offset("qcom,sm8250-gpi-dma", 0xa00000) == -EINVAL);
    property_result = -EOVERFLOW;
    assert(select_offset("qcom,sm8250-gpi-dma", 0xa00000) == -EINVAL);
}
''')

    def test_runner_preserves_input_and_failure_output(self):
        command = [sys.executable, "-c", "import sys; "
                   "print(sys.stdin.read()); print('supplier failed', file=sys.stderr); "
                   "sys.exit(23)"]
        with self.assertRaises(subprocess.CalledProcessError) as caught:
            run_command(command, input="fixture input", capture_output=True,
                        text=True, check=True)
        self.assertEqual(caught.exception.returncode, 23)
        self.assertEqual(caught.exception.stdout, "fixture input\n")
        self.assertEqual(caught.exception.stderr, "supplier failed\n")

    def test_runner_timeout_cleans_descendants(self):
        worker = '''import signal, subprocess, sys
p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
def stop(signum, frame):
    p.wait(timeout=1)
    sys.exit(0)
signal.signal(signal.SIGTERM, stop)
print(p.pid, flush=True)
while True: signal.pause()
'''
        start = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired) as caught:
            run_command([sys.executable, "-c", worker], timeout=0.5,
                        capture_output=True, text=True)
        child = int(caught.exception.output.strip())
        with self.assertRaises(ProcessLookupError):
            os.kill(child, 0)
        self.assertLess(time.monotonic() - start, 3)
        # An independent case must still run after the timed-out stage.
        run_command([sys.executable, "-c", "print('runner continues after timeout')"], check=True)

    def test_missing_signal_fails_inside_fixture(self):
        start = time.monotonic()
        with self.assertRaises(subprocess.CalledProcessError) as caught:
            run_c(COMMON + '#include <semaphore.h>\nint main(void) { sem_t s; '
                  'assert(!sem_init(&s, 0, 0)); sem_wait(&s); return 0; }', pthread=True)
        self.assertEqual(caught.exception.returncode, 124)
        self.assertLess(time.monotonic() - start, 5)

    def test_gpi_pause_release(self):
        path = "drivers/dma/qcom/gpi.c"
        run_c(COMMON + GPI + function(path, "gpi_quarantine") +
              function(path, "gpi_send_cmd") +
              function(path, "gpi_stop_chan") + function(path, "gpi_pause") +
              function(path, "gpi_drain_callbacks") + function(path, "gpi_stop_channels") +
              r'''
static void vchan_synchronize(struct virt_dma_chan *vc) { tasklet_kill(&vc->task); }
static unsigned int discarded[2];
static void gpi_reset_chan(struct gchan *c) {
    assert(!c->gpii->gchan[0].started && !c->gpii->gchan[1].started);
    assert(c->vc.task && c->gpii->ev_task);
    discarded[c->chid]++;
}

static void vchan_free_chan_resources(struct virt_dma_chan *vc) { assert(vc->task); }
#define kfree(p) ((void)(p))
''' + function(path, "gpi_free_chan_memory") + function(path, "gpi_unprepare") +
              function(path, "gpi_free_chan_resources") + r'''
static void setup(struct gpii *g, struct gpi_dev *dev) {
    memset(g, 0, sizeof(*g));
    g->gpi_dev = dev;
    g->ev_allocated = g->ev_ring.configured = g->configured_irq = hw_ev = true;
    g->pm_state = ACTIVE_STATE;
    for (int i = 0; i < 2; i++) {
        struct gchan *c = &g->gchan[i];
        c->gpii = g;
        c->chid = i;
        c->ch_cntxt_base_reg = &c->hw_state;
        c->pm_state = ACTIVE_STATE;
        c->started = c->allocated = c->resources_allocated = c->ch_ring.configured = true;
        hw_ch[i] = true;
    }
    irq_depth = irq_enables = steps = fail_at = 0;
}
int main(void) {
    struct gpi_dev dev = {};
    struct gpii g;

    for (int fail = 0; fail < 2; fail++) {
        setup(&g, &dev);
        assert(!gpi_pause(&g.gchan[0].chan) && irq_depth == 1);
        assert(!gpi_pause(&g.gchan[1].chan) && irq_depth == 1);
        memset(discarded, 0, sizeof(discarded));
        if (fail)
            fail_at = steps + 2;
        gpi_free_chan_resources(&g.gchan[0].chan);
        assert(g.gchan[1].ch_ring.configured);
        assert(discarded[0] == !fail && discarded[1] == !fail);
        assert(!irq_depth && irq_enables == 1);
        assert(g.gchan[0].allocated == fail && g.gchan[0].ch_ring.configured == fail);
        if (fail) {
            assert(g.pm_state == PREPARE_TERMINATE);
            int sent = steps;

            g.gchan[1].hw_state = gpi_cmd_info[GPI_CH_CMD_RESET].state;
            gpi_free_chan_resources(&g.gchan[1].chan);
            assert(steps == sent && g.ev_ring.configured && g.gchan[0].ch_ring.configured);
            continue;
        }
        gpi_free_chan_resources(&g.gchan[1].chan);
        assert(!g.ev_allocated && !g.ev_ring.configured && !g.configured_irq);
        assert(!g.gchan[0].ch_ring.configured && !g.gchan[1].ch_ring.configured);
        assert(!irq_depth && irq_enables == 1);
    }
}
''')

    def test_gpi_control_irq_ownership(self):
        path = "drivers/dma/qcom/gpi.c"
        run_c(COMMON + GPI + r'''
#define GPII_n_CNTXT_SRC_GPII_CH_IRQ_OFFS(id) 0
#define GPII_n_CNTXT_SRC_CH_IRQ_CLR_OFFS(id) 4
#define GPII_n_CNTXT_SRC_EV_CH_IRQ_OFFS(id) 8
#define GPII_n_CNTXT_SRC_EV_CH_IRQ_CLR_OFFS(id) 12
#define GPII_n_EV_k_CNTXT_0_CHSTATE 0xf
#define CH_STATE_STOP_IN_PROC 4
#define CH_STATE_ERROR 15
#define CH_STATE_NOT_ALLOCATED 0
#define EV_STATE_NOT_ALLOCATED 0
static void ack_control_irq(struct gpii *g, void *addr, u32 sources) {
    if (addr == g->regs + GPII_n_CNTXT_SRC_CH_IRQ_CLR_OFFS(0))
        ((u32 *)g->regs)[0] &= ~sources;
    else {
        assert(addr == g->regs + GPII_n_CNTXT_SRC_EV_CH_IRQ_CLR_OFFS(0));
        ((u32 *)g->regs)[2] &= ~sources;
    }
}
static void complete(struct completion *c) { c->done++; }
''' + '\n'.join(function(path, name) for name in (
            "gpi_quarantine", "gpi_send_cmd", "gpi_complete_cmd", "gpi_process_ch_ctrl_irq",
            "gpi_process_ev_ctrl_irq")) + r'''
static bool deliver_match;
static void handle_control_irqs(struct gpii *g) {
    u32 *regs = g->regs;
    bool channel = IS_CHAN_CMD(g->gpi_cmd);

    regs[0] = BIT(0);
    regs[2] = channel ? BIT(0) : BIT(1);
    gpi_process_ch_ctrl_irq(g);
    gpi_process_ev_ctrl_irq(g);
    assert(!regs[0] && !regs[2] && !g->cmd_completion.done);
    if (!deliver_match)
        return;

    if (channel) {
        regs[0] = BIT(1);
        gpi_process_ch_ctrl_irq(g);
    } else {
        regs[2] = BIT(0);
        gpi_process_ev_ctrl_irq(g);
    }
    assert(g->cmd_completion.done == 1);
}

int main(void) {
    struct gpii g = { .gpi_cmd = GPI_MAX_CMD, .ev_allocated = true };
    struct gchan *ch = &g.gchan[1];
    u32 regs[4] = {};
    u32 ch_state = 1, ev_state = 1;

    g.regs = regs;
    g.ev_cntxt_base_reg = &ev_state;
    ch->chid = 1;
    ch->ch_cntxt_base_reg = &ch_state;
    ch->allocated = true;
    clear_control_irq = ack_control_irq;
    deliver_control_irq = handle_control_irqs;

    assert(gpi_send_cmd(&g, ch, GPI_CH_CMD_DE_ALLOC) == -EIO && ch->allocated);
    assert(gpi_send_cmd(&g, NULL, GPI_EV_CMD_DEALLOC) == -EIO && g.ev_allocated && steps == 1);
    regs[0] = BIT(1);
    regs[2] = BIT(0);
    gpi_process_ch_ctrl_irq(&g);
    gpi_process_ev_ctrl_irq(&g);
    assert(!regs[0] && !regs[2] && !g.cmd_completion.done);
    assert(gpi_send_cmd(&g, ch, GPI_CH_CMD_DE_ALLOC) == -EIO && steps == 1);

    g.cmd_timed_out = false; /* Fresh hardware instance after reboot. */
    deliver_match = true;
    ch_state = CH_STATE_ERROR;
    assert(gpi_send_cmd(&g, ch, GPI_CH_CMD_DE_ALLOC) == -EIO && ch->allocated);
    assert(g.cmd_timed_out && g.pm_state == PREPARE_TERMINATE);
    assert(gpi_send_cmd(&g, NULL, GPI_EV_CMD_DEALLOC) == -EIO && steps == 2);

    memset(&g, 0, sizeof(g));
    memset(regs, 0, sizeof(regs));
    g.gpi_cmd = GPI_MAX_CMD;
    g.ev_allocated = true;
    g.regs = regs;
    g.ev_cntxt_base_reg = &ev_state;
    ch = &g.gchan[1];
    ch->chid = 1;
    ch->ch_cntxt_base_reg = &ch_state;
    ch->allocated = true;
    ch_state = 1;
    assert(!gpi_send_cmd(&g, ch, GPI_CH_CMD_DE_ALLOC) && !ch->allocated);
    deliver_match = false;
    assert(gpi_send_cmd(&g, NULL, GPI_EV_CMD_DEALLOC) == -EIO && g.ev_allocated);
    regs[2] = BIT(0);
    gpi_process_ev_ctrl_irq(&g);
    assert(!g.cmd_completion.done && g.ev_allocated);
    assert(gpi_send_cmd(&g, NULL, GPI_EV_CMD_DEALLOC) == -EIO && steps == 4);
    return 0;
}
''')

    def test_dma_managed_consumer(self):
        path = "drivers/dma/dmaengine.c"
        run_c(COMMON + r'''
#include <stdlib.h>
struct fwnode_handle { int type; };
enum dl_dev_state { DL_DEV_NO_DRIVER, DL_DEV_PROBING, DL_DEV_DRIVER_BOUND, DL_DEV_UNBINDING };
struct device {
    struct fwnode_handle fwnode;
    struct { int status; } links;
    int kobj;
};
struct dma_device {
    struct device *dev;
    bool requires_managed_consumer;
    int privatecnt, cap_mask;
    struct { int fn; } filter;
};
struct dma_chan_dev { struct device device; };
struct dma_chan {
    struct dma_device *device;
    struct dma_chan_dev *dev;
    struct device *slave;
    char *name;
    int client_count;
};
struct dma_slave_map { int param; };
typedef int dma_cap_mask_t;
#define EPROBE_DEFER 517
#define DMA_SLAVE 0
#define DMA_PRIVATE 1
#define DMA_SLAVE_NAME "slave"
#define GFP_KERNEL 0
#define WARN_ON(x) (x)
#define WARN_ONCE(x, ...) assert(!(x))
#define READ_ONCE(x) (x)
#define mutex_lock(lock) ((void)(lock))
#define mutex_unlock(lock) ((void)(lock))
#define dev_warn(...) ((void)0)
#define PTR_ERR(p) ((long)(p))
#define ERR_PTR(e) ((void *)(long)(e))
#define IS_ERR(p) ((unsigned long)(p) >= (unsigned long)-4095)
#define IS_ERR_OR_NULL(p) (!(p) || IS_ERR(p))
#define dev_fwnode(dev) (&(dev)->fwnode)
#define is_of_node(fw) ((fw)->type == 1)
#define is_acpi_device_node(fw) false
#define to_of_node(fw) (fw)
#define dma_cap_zero(mask) ((mask) = 0)
#define dma_cap_set(i, mask) ((mask) |= 1 << (i))
#define dma_cap_clear(i, mask) ((mask) &= ~(1 << (i)))
#define list_for_each_entry_safe(d, n, head, field) for ((d) = NULL; (d); )
#define kasprintf(...) strdup("dma:tx")
#define kfree free
#define DL_FLAG_AUTOREMOVE_CONSUMER 1
static struct device supplier = { .links.status = DL_DEV_DRIVER_BOUND };
static struct device consumer = { .fwnode.type = 1, .links.status = DL_DEV_PROBING };
static struct dma_device provider = { .dev = &supplier, .requires_managed_consumer = true };
static struct dma_chan_dev classdev;
static struct dma_chan chan = { .device = &provider, .dev = &classdev };
static int dma_list_mutex, link_count, sysfs_links;
static bool fail_link, unbind_during_link;
static void *device_link_add(struct device *c, struct device *s, unsigned int flags) {
    assert(c == &consumer && s == &supplier && flags == DL_FLAG_AUTOREMOVE_CONSUMER);
    assert(chan.client_count == 1 && !sysfs_links);
    if (unbind_during_link)
        s->links.status = DL_DEV_UNBINDING;
    if (fail_link)
        return NULL;
    link_count++;
    return s;
}
static struct dma_chan *of_dma_request_slave_channel(struct fwnode_handle *np, const char *name) {
    assert(np == &consumer.fwnode && !chan.client_count);
    provider.privatecnt++;
    chan.client_count++;
    return &chan;
}
static struct dma_chan *of_dma_request_chan(struct fwnode_handle *np, const char *name,
                                           struct device *dev) {
    assert(dev == &consumer);
    return of_dma_request_slave_channel(np, name);
}
static struct dma_chan *acpi_dma_request_slave_chan_by_name(struct device *dev, const char *name) {
    return ERR_PTR(-ENODEV);
}
static struct dma_slave_map *dma_filter_match(struct dma_device *d, const char *name,
                                             struct device *dev) { return NULL; }
static struct dma_chan *find_candidate(struct dma_device *dev, dma_cap_mask_t *mask,
                                      int fn, int param) { return NULL; }
static int sysfs_create_link(int *from, int *to, const char *name) { sysfs_links++; return 0; }
static void sysfs_remove_link(int *from, const char *name) { assert(sysfs_links > 0); sysfs_links--; }
static void dma_chan_put(struct dma_chan *c) {
    assert(c->client_count == 1 && !sysfs_links && !c->slave && !c->name);
    c->client_count--;
}
void dma_release_channel(struct dma_chan *chan);
''' + function(path, "dma_request_chan", static=False) +
              function(path, "dma_release_channel", static=False) + r'''
int main(void) {
    assert(dma_request_chan(&consumer, "tx") == &chan);
    assert(link_count == 1 && sysfs_links == 2);
    dma_release_channel(&chan);
    assert(!chan.client_count && !sysfs_links);
    fail_link = true;
    assert(IS_ERR(dma_request_chan(&consumer, "tx")) && !chan.client_count && !sysfs_links);
    fail_link = false;
    unbind_during_link = true;
    assert(PTR_ERR(dma_request_chan(&consumer, "tx")) == -EPROBE_DEFER);
    assert(!chan.client_count && !sysfs_links);
    unbind_during_link = false;
    supplier.links.status = DL_DEV_DRIVER_BOUND;
    consumer.links.status = DL_DEV_NO_DRIVER;
    assert(IS_ERR(dma_request_chan(&consumer, "tx")) && !chan.client_count && !sysfs_links);
    provider.requires_managed_consumer = false;
    assert(dma_request_chan(&consumer, "tx") == &chan);
    dma_release_channel(&chan);
}
''')

    def test_gpi_terminate_dma_ownership(self):
        path = "drivers/dma/qcom/gpi.c"
        real = '\n'.join(function(path, name) for name in (
            "gpi_quarantine", "gpi_send_cmd", "gpi_stop_chan", "gpi_drain_callbacks",
            "gpi_synchronize", "gpi_stop_channels", "gpi_terminate_all",
        ))
        shim = r'''
static bool referenced[2], fail_rearm;
static unsigned int cleaned, stale;
static void vchan_synchronize(struct virt_dma_chan *vc) { tasklet_kill(&vc->task); }
static void gpi_reset_chan(struct gchan *c) {
 assert(c->vc.task && c->gpii->ev_task && irq_syncs > 0);
 assert(!c->gpii->gchan[0].started && !c->gpii->gchan[1].started);
 assert(referenced[c->chid]);
 referenced[c->chid] = false;
 cleaned++;
}
static int gpi_alloc_chan(struct gchan *c, bool alloc) {
 assert(!alloc && cleaned == 2 && stale);
 return fail_rearm ? -EIO : 0;
}
static void gpi_process_events(struct gpii *g) {
 assert(g->pm_lock && g->pm_state == PREPARE_TERMINATE);
 assert(!referenced[0] && !referenced[1]);
 stale++;
}
'''
        test = r'''
static void setup(struct gpii *g, struct gpi_dev *dev) {
 memset(g, 0, sizeof(*g)); current = g; g->gpi_dev = dev;
 g->pm_state = ACTIVE_STATE;
 g->ev_allocated = g->ev_ring.configured = g->configured_irq = true;
 for (int i = 0; i < 2; i++) {
     struct gchan *c = &g->gchan[i];
     c->gpii = g; c->chid = i; c->ch_cntxt_base_reg = &c->hw_state;
     c->pm_state = ACTIVE_STATE; c->hw_state = gpi_cmd_info[GPI_CH_CMD_START].state;
     c->started = c->allocated = referenced[i] = true;
 }
 cleaned = stale = steps = fail_at = irq_syncs = 0;
 fail_rearm = false;
}
int main(void) {
 struct gpii g;
 struct gpi_dev dev = {};
 const int stop_or_reset[] = {GPI_CH_CMD_STOP, GPI_CH_CMD_STOP,
                              GPI_CH_CMD_RESET, GPI_CH_CMD_RESET};

 for (int fault = 1; fault <= 4; fault++) {
     int ch = (fault - 1) % 2;
     int sent;

     setup(&g, &dev);
     fail_at = fault;
     assert(gpi_terminate_all(&g.gchan[0].chan) == -EIO);
     assert(g.pm_state == PREPARE_TERMINATE && !cleaned && irq_syncs == 1);
     assert(g.gchan[0].vc.task && g.gchan[1].vc.task);
     assert(referenced[0] && referenced[1]);

     fail_at = 0;
     sent = steps;
     assert(gpi_terminate_all(&g.gchan[0].chan) == -EIO);
     /* Late state changes cannot transfer ownership back to software. */
     assert(steps == sent && !cleaned);
     g.gchan[ch].hw_state = gpi_cmd_info[stop_or_reset[fault - 1]].state;
     assert(gpi_terminate_all(&g.gchan[0].chan) == -EIO);
     assert(g.pm_state == PREPARE_TERMINATE && steps == sent && !cleaned && !stale);
 }

 for (int fault = 0; fault < 2; fault++) {
     setup(&g, &dev);
     fail_rearm = fault == 0;
     fail_at = fault ? 6 : 0;
     assert(!gpi_terminate_all(&g.gchan[0].chan));
     assert(cleaned == 2 && g.pm_state == PREPARE_TERMINATE);
     assert(g.gchan[0].pm_state != ACTIVE_STATE && g.gchan[1].pm_state != ACTIVE_STATE);
 }
 puts("GPI: STOP/RESET timeout retains both mappings across late status and retry PASS");
}
'''
        run_c(COMMON + GPI + shim + real + test)

    def test_gpi_linked_read_does_not_consume_next_write_completion(self):
        run_c(COMMON + r'''
#include <stddef.h>
#define QCOM_GPI_I2C 3
#define GPI_TX_CHAN 0
#define spin_lock_irqsave(lock, flags) do { (flags) = 0; assert(!(*(lock))++); } while (0)
#define spin_unlock_irqrestore(lock, flags) assert(!(flags) && (*(lock))-- == 1)
struct list_head { struct list_head *next, *prev; };
#define LIST_HEAD(name) struct list_head name = { &name, &name }
#define entry(ptr, type, member) ((type *)((char *)(ptr) - offsetof(type, member)))
#define list_for_each_entry(pos, head, member) \
    for (struct list_head *link = (head)->next; \
         link != (head) && ((pos) = entry(link, __typeof__(*(pos)), member)); link = link->next)

static void add_tail(struct list_head *node, struct list_head *head)
{
    node->next = head;
    node->prev = head->prev;
    head->prev->next = node;
    head->prev = node;
}
static void remove_entry(struct list_head *node)
{
    node->prev->next = node->next;
    node->next->prev = node->prev;
}
static void list_move_tail(struct list_head *node, struct list_head *head)
{
    remove_entry(node);
    add_tail(node, head);
}

struct virt_dma_desc { struct list_head node; int tx; };
struct virt_dma_chan { struct list_head desc_issued; int lock; };
struct gpi_desc { struct virt_dma_desc vd; bool i2c_read_cmd; u32 first_tre, num_tre; };
struct gpi_ring { void *base; u32 len, el_size, elements; };
struct gchan { struct gpi_ring ch_ring; struct virt_dma_chan vc; int protocol, chid; };
static int released;

static struct gpi_desc *to_gpi_desc(struct virt_dma_desc *desc)
{
    return entry(desc, struct gpi_desc, vd);
}
static struct virt_dma_desc *vchan_next_desc(struct virt_dma_chan *vc)
{
    struct list_head *head = &vc->desc_issued;
    assert(vc->lock == 1);
    return head->next == head ? NULL : entry(head->next, struct virt_dma_desc, node);
}
static void dma_cookie_complete(int *cookie)
{
    assert(*cookie);
    *cookie = 0;
}
static void vchan_dma_desc_free_list(struct virt_dma_chan *vc, struct list_head *head)
{
    assert(!vc->lock);
    while (head->next != head) {
        struct virt_dma_desc *vd = entry(head->next, struct virt_dma_desc, node);
        assert(!vd->tx && to_gpi_desc(vd)->i2c_read_cmd);
        remove_entry(&vd->node);
        released++;
    }
}
''' + function("drivers/dma/qcom/gpi.c", "gpi_event_desc") + r'''
int main(void)
{
    char ring[8][16];
    struct gchan tx = {
        .ch_ring = { ring, sizeof(ring), sizeof(ring[0]), 8 },
        .protocol = QCOM_GPI_I2C, .chid = GPI_TX_CHAN,
    };
    struct list_head *issued = &tx.vc.desc_issued;
    struct gpi_desc go = { .vd.tx = 1, .i2c_read_cmd = true, .first_tre = 7, .num_tre = 2 };
    struct gpi_desc write = { .vd.tx = 2, .first_tre = 1, .num_tre = 3 };
    struct gpi_desc later = { .vd.tx = 3, .first_tre = 4, .num_tre = 2 };

    issued->next = issued->prev = issued;
    add_tail(&go.vd.node, issued);
    add_tail(&write.vd.node, issued);
    add_tail(&later.vd.node, issued);
    assert(gpi_event_desc(&tx, ring[0]) == &go.vd && !released);
    assert(!gpi_event_desc(&tx, ring[5]) && !released);
    assert(!gpi_event_desc(&tx, ring[6]) && !released);
    assert(gpi_event_desc(&tx, ring[3]) == &write.vd);
    assert(released == 1 && write.vd.tx == 2 && issued->next == &write.vd.node);
    assert(!gpi_event_desc(&tx, ring[0]) && released == 1);
    tx.chid = 1;
    assert(gpi_event_desc(&tx, ring[0]) == &write.vd);
}
''')

    def test_geni_gpi_consumer_buffer_lifetime(self):
        i2c = "drivers/i2c/busses/i2c-qcom-geni.c"
        header = "include/linux/dma/qcom-gpi-dma.h"
        # Compile the consumers and the shared release path with DMA callbacks
        # held until the stop stub has observed a hardware completion.
        src = (ROOT / i2c).read_text()
        xfer = src[src.index("struct geni_i2c_gpi_msg {"):]
        xfer = xfer[:xfer.index("};") + 2]
        hdr = (ROOT / header).read_text()
        config = hdr[hdr.index("struct gpi_i2c_dma_buf {"):hdr.index("#endif")]
        real = '\n'.join(function(i2c, name) for name in (
            "i2c_gpi_cb_result", "i2c_gpi_read_cmd_result", "geni_i2c_gpi_map_buf",
            "geni_i2c_gpi_submit", "geni_i2c_gpi_stop", "geni_i2c_gpi_xfer",
        ))
        shim = r'''
#include <stdlib.h>
typedef unsigned long dma_addr_t;
typedef int dma_cookie_t;
typedef unsigned int refcount_t;
typedef uint16_t u16;
#define GFP_KERNEL 0
#define I2C_M_RD 1
#define I2C_M_DMA_SAFE 2
#define I2C_WRITE 1
#define I2C_READ 2
#define I2C_PACK_TX 1
#define I2C_PACK_RX 2
#define XFER_TIMEOUT 100
#define DMA_PREP_INTERRUPT 1
#define DMA_CTRL_ACK 2
#define DMA_TRANS_NOERROR 0
#define PTR_ERR(p) ((intptr_t)(p))
#define ERR_PTR(n) ((void *)(intptr_t)(n))
#define IS_ERR(p) ((uintptr_t)(p) >= (uintptr_t)-4095)
#define kzalloc_obj(x) calloc(1, sizeof(x))
#define kzalloc(n, flag) calloc(1, n)
#define READ_ONCE(v) (v)
#define WRITE_ONCE(v, x) ((v) = (x))
#define kfree free
enum i2c_op { UNUSED_OP };
enum dma_transfer_direction { DMA_DEV_TO_MEM, DMA_MEM_TO_DEV };
enum dma_data_direction { DMA_TO_DEVICE, DMA_FROM_DEVICE };
struct device { struct device *parent; };
struct completion { bool done; };
struct i2c_msg { unsigned addr, len, flags; unsigned char *buf; };
struct dma_chan { bool rx; };
struct dmaengine_result { int result; };
struct dma_async_tx_descriptor {
    void (*callback_result)(void *, const struct dmaengine_result *);
    void *callback_param;
    struct gpi_i2c_dma_buf *held;
};
struct dma_slave_config { void *peripheral_config; size_t peripheral_size; };
struct geni_i2c_clk_fld { unsigned t_cycle_cnt, t_high_cnt, t_low_cnt, clk_div; };
struct geni_i2c_dev {
    struct { struct device *dev; } se;
    const struct geni_i2c_clk_fld *clk_fld;
    struct dma_chan *tx_c, *rx_c;
    bool gpi_stop_failed;
};
static struct dma_async_tx_descriptor descriptors[2];
static bool fail_stop, fail_rx_prep, timeout, io_error, tx_only;
static int mapped, synced, issued, stops, dev_refs;
static unsigned char caller[4];
static struct device wrapper, i2c_dev = { &wrapper };
static void init_completion(struct completion *c) { c->done = false; }
static void complete(struct completion *c) { c->done = true; }
static int wait_for_completion_timeout(struct completion *c, int limit) { return c->done; }
static void refcount_set(refcount_t *r, unsigned n) { *r = n; }
static bool refcount_dec_and_test(refcount_t *r) { assert(*r); return !--*r; }
static struct device *get_device(struct device *dev) { dev_refs++; return dev; }
static void put_device(struct device *dev) { assert(dev_refs == 1); dev_refs--; }
static void *kmemdup(const void *source, size_t n, int flags) {
    void *dest = malloc(n);
    if (dest)
        memcpy(dest, source, n);
    return dest;
}
static dma_addr_t dma_map_single(struct device *dev, void *ptr, size_t n, int dir) {
    assert(dev == &wrapper && ptr != caller && !mapped);
    mapped++;
    return (uintptr_t)ptr;
}
static int dma_mapping_error(struct device *dev, dma_addr_t addr) { return !addr; }
static void dma_unmap_single(struct device *dev, dma_addr_t addr, size_t n, int dir) {
    assert(dev == &wrapper && addr != (uintptr_t)caller && mapped == 1);
    mapped--;
}
static void dma_sync_single_for_cpu(struct device *dev, dma_addr_t addr, size_t n, int dir) {
    assert(mapped == 1 && dev == &wrapper && dir == DMA_FROM_DEVICE);
    synced++;
}
'''
        dma = r'''
static struct dma_async_tx_descriptor *dmaengine_prep_config_single(
    struct dma_chan *chan, dma_addr_t addr, size_t n, enum dma_transfer_direction dir,
    int flags, struct dma_slave_config *cfg)
{
    struct gpi_i2c_config *g = cfg->peripheral_config;
    struct dma_async_tx_descriptor *desc = &descriptors[chan->rx];

    if (fail_rx_prep && chan->rx)
        return NULL;
    assert(g->buf && g->buf->refs && !desc->held);
    assert(addr == (g->multi_msg && !chan->rx ? 0 : g->buf->addr));
    assert(g->buf->addr != (uintptr_t)caller);
    g->buf->refs++;
    desc->held = g->buf;
    return desc;
}
static dma_cookie_t dmaengine_submit(struct dma_async_tx_descriptor *desc) { return 1; }
static int dma_submit_error(dma_cookie_t cookie) { return cookie < 0 ? cookie : 0; }
static void drop_descriptor(struct dma_async_tx_descriptor *desc)
{
    gpi_i2c_dma_buf_put(desc->held);
    desc->held = NULL;
}
static void dma_async_issue_pending(struct dma_chan *chan)
{
    const struct dmaengine_result success = {};
    const struct dmaengine_result failure = { .result = 1 };
    struct dma_async_tx_descriptor *tx = &descriptors[0];
    struct dma_async_tx_descriptor *rx = &descriptors[1];

    issued++;
    if (timeout || chan->rx)
        return;

    if (rx->held && !io_error) {
        memset(rx->held->data, 0x42, rx->held->len);
        if (!tx_only)
            rx->callback_result(rx->callback_param, &success);
    }
    tx->callback_result(tx->callback_param, io_error ? &failure : &success);
    drop_descriptor(rx);
    drop_descriptor(tx);
}
static int dmaengine_terminate_sync(struct dma_chan *chan)
{
    assert(!chan->rx);
    stops++;
    if (fail_stop)
        return -EIO;
    drop_descriptor(&descriptors[0]);
    drop_descriptor(&descriptors[1]);
    return 0;
}
'''
        test = r'''
int main(void)
{
    struct dma_chan tx = {}, rx = { .rx = true };
    struct geni_i2c_clk_fld clock = {};
    struct geni_i2c_dev gi2c = {.se.dev = &i2c_dev, .clk_fld = &clock,
                                 .tx_c = &tx, .rx_c = &rx};
    struct i2c_msg msg = {.addr = 0x38, .len = sizeof(caller),
                          .flags = I2C_M_RD | I2C_M_DMA_SAFE, .buf = caller};

    assert(geni_i2c_gpi_xfer(&gi2c, &msg, 1) == 1);
    assert(synced == 1 && !mapped && !dev_refs && caller[0] == 0x42);

    fail_rx_prep = fail_stop = true;
    assert(geni_i2c_gpi_xfer(&gi2c, &msg, 1) == -EIO);
    assert(gi2c.gpi_stop_failed && mapped == 1 && dev_refs == 1);
    assert(descriptors[0].held && descriptors[0].held->refs == 1);
    assert(geni_i2c_gpi_xfer(&gi2c, &msg, 1) == -EIO);
    assert(issued == 2 && stops == 2 && synced == 1 && mapped == 1);
    fail_rx_prep = fail_stop = false;
    assert(geni_i2c_gpi_xfer(&gi2c, &msg, 1) == 1);
    assert(!gi2c.gpi_stop_failed && synced == 2 && !mapped && !dev_refs);

    timeout = fail_stop = true;
    assert(geni_i2c_gpi_xfer(&gi2c, &msg, 1) == -ETIMEDOUT);
    assert(descriptors[0].held == descriptors[1].held);
    assert(mapped == 1 && descriptors[1].held->refs == 2);
    fail_stop = timeout = false;
    io_error = true;
    assert(geni_i2c_gpi_xfer(&gi2c, &msg, 1) == -EIO);
    assert(!mapped && !dev_refs && synced == 2);

    io_error = false;
    tx_only = true;
    assert(geni_i2c_gpi_xfer(&gi2c, &msg, 1) == -ETIMEDOUT);
    assert(!mapped && !dev_refs && synced == 2);
    puts("GENI GPI: driver buffer, failed RX prep, timeout quarantine and retry PASS");
}
'''
        run_c(COMMON + shim + config + xfer + dma + real + test)

    def test_gpi_init_rollback(self):
        path = "drivers/dma/qcom/gpi.c"
        run_c(COMMON + GPI + function(path, "gpi_quarantine") +
              function(path, "gpi_send_cmd") + r'''
static void vchan_synchronize(struct virt_dma_chan *vc) { tasklet_kill(&vc->task); }
static unsigned int discarded[2];
static void gpi_reset_chan(struct gchan *c) {
    assert(!c->gpii->gchan[0].started && !c->gpii->gchan[1].started);
    assert(c->vc.task && c->gpii->ev_task);
    discarded[c->chid]++;
}

static void vchan_free_chan_resources(struct virt_dma_chan *vc) { assert(vc->task == 1); }
#define kfree(p) ((void)(p))
static int gpi_alloc_chan(struct gchan *c, bool alloc) {
 return gpi_send_cmd(c->gpii, c, GPI_CH_CMD_ALLOCATE);
}
static int gpi_alloc_ev_chan(struct gpii *g) {
 int ret = gpi_send_cmd(g, NULL, GPI_EV_CMD_ALLOCATE);
 if (!ret) g->pm_state = ACTIVE_STATE;
 return ret;
}
''' + function(path, "gpi_free_chan_memory") + function(path, "gpi_start_chan") + function(path, "gpi_stop_chan") +
              function(path, "gpi_drain_callbacks") + function(path, "gpi_stop_channels") +
              function(path, "gpi_unprepare") + function(path, "gpi_ch_init") +
              function(path, "gpi_alloc_chan_resources") + r'''
static void init(struct gpii *g, struct gpi_dev *dev) {
 memset(g, 0, sizeof(*g)); g->gpi_dev = dev; current = g;
 for (int i = 0; i < 2; i++) {
    g->gchan[i].gpii = g; g->gchan[i].chid = i;
    g->gchan[i].ch_cntxt_base_reg = &g->gchan[i].hw_state;
 }
 steps = ring_allocs = fail_at = fail_ring = fail_irq = 0;
 memset(discarded, 0, sizeof(discarded));
 memset(count, 0, sizeof(count)); memset(hw_ch, 0, sizeof(hw_ch)); hw_ev = false;
 assert(!gpi_alloc_chan_resources(&g->gchan[0].chan));
 assert(g->gchan[0].ch_ring.configured && !g->ev_ring.configured);
 ring_allocs = 0;
}
static void clean(struct gpii *g) {
 assert(!gpi_unprepare(g));
 for (int i = 0; i < 2; i++) if (g->gchan[i].ch_ring.configured)
     gpi_free_ring(&g->gchan[i].ch_ring, g);
}
int main(void) {
 struct gpi_dev dev = {}; struct gpii g;
 for (int fault = 1; fault <= 5; fault++) {
   init(&g, &dev); fail_at = fault;
   assert(gpi_alloc_chan_resources(&g.gchan[1].chan) == -EIO);
   assert(g.cmd_timed_out && g.pm_state == PREPARE_TERMINATE && g.configured_irq);
   assert(g.gchan[0].ch_ring.configured && g.gchan[1].ch_ring.configured);
   assert(g.ev_ring.configured && steps == fault);
   fail_at = 0;
   assert(gpi_alloc_chan_resources(&g.gchan[1].chan) == -EIO);
   assert(gpi_unprepare(&g) == -EIO && steps == fault);
 }
 init(&g, &dev);
 assert(!gpi_alloc_chan_resources(&g.gchan[1].chan));
 assert(g.pm_state == ACTIVE_STATE);
 clean(&g);
 assert(count[GPI_CH_CMD_DE_ALLOC][0] == 1 && count[GPI_CH_CMD_DE_ALLOC][1] == 1);
 assert(trace_cmd[steps - 3] == GPI_CH_CMD_DE_ALLOC && trace_ch[steps - 3] == 1);
 assert(trace_cmd[steps - 2] == GPI_CH_CMD_DE_ALLOC && trace_ch[steps - 2] == 0);
 assert(trace_cmd[steps - 1] == GPI_EV_CMD_DEALLOC);
 for (int fault = 1; fault <= 2; fault++) {
   init(&g, &dev); fail_ring = fault;
   assert(gpi_alloc_chan_resources(&g.gchan[1].chan) == -ENOMEM);
   assert(!g.gchan[1].ch_ring.configured && !g.ev_ring.configured);
   clean(&g);
 }
 init(&g, &dev); fail_irq = true;
 assert(gpi_alloc_chan_resources(&g.gchan[1].chan) == -EIO);
 assert(g.pm_state == DISABLE_STATE && !g.ev_ring.configured); clean(&g);
 init(&g, &dev); g.gchan[1].protocol = 1;
 assert(gpi_alloc_chan_resources(&g.gchan[1].chan) == -EINVAL);
 assert(!g.gchan[1].ch_ring.configured); clean(&g);
 for (int fault = 5; fault <= 7; fault++) {
   init(&g, &dev);
   assert(!gpi_alloc_chan_resources(&g.gchan[1].chan));
   fail_at = steps + fault;
   assert(gpi_unprepare(&g) == -EIO);
   assert(g.cmd_timed_out && g.ev_ring.configured);
   assert(g.gchan[0].ch_ring.configured && g.gchan[1].ch_ring.configured);
   assert(!discarded[0] && !discarded[1]);
   assert(gpi_unprepare(&g) == -EIO && steps == fail_at);
 }
 dev.removing = true;
 assert(gpi_alloc_chan_resources(&g.gchan[0].chan) == -ENODEV);
 puts("GPI: initialization and deallocation timeouts retain rings; non-hardware failures unwind PASS");
}
''')


    def test_qca_rx_power_cycle(self):
        path = "drivers/bluetooth/hci_qca.c"
        run_c(COMMON + QCA +
              function("net/bluetooth/hci_h4.c", "h4_recv_skb", False) +
              function("drivers/bluetooth/hci_h4.c", "h4_recv_buf", False) +
              function(path, "qca_set_rx") + function(path, "qca_recv") + r'''
static const u8 response[] = { 4, 0x0e, 4, 1, 0x48, 0xfc, 1 };
static struct qca_data qca;
static struct hci_uart hu = { .priv = &qca, .flags = 1 };
static void *receive(void *arg) { assert(qca_recv(&hu, response, 6) == 6); return NULL; }
static void *power_off(void *arg) {
 notify_disable = true; qca_set_rx(&hu, false); atomic_store(&disabled, true); return NULL;
}
int main(void) {
 pthread_mutex_init(&qca.rx_lock, NULL); qca_set_rx(&hu, true);
 /* Negative control: the real H4 parser misuses the next frame's type. */
 assert(qca_recv(&hu, response, 6) == 6 && qca.rx_skb);
 assert(qca_recv(&hu, response, 7) == -EILSEQ && status == 4);
 events = 0;
 for (int split = 1; split <= 6; split++) {
   qca_set_rx(&hu, true);
   assert(qca_recv(&hu, response, split) == split && qca.rx_skb);
   qca.flags = (1UL << QCA_BAUDRATE_PENDING) | (1UL << QCA_DROP_VENDOR_EVENT);
   hu.padding = 3;
   qca_set_rx(&hu, false);
   assert(!qca.rx_skb && !hu.padding && !live_skbs && !qca.flags);
   assert(qca.baudrate_status == -ESHUTDOWN);
   assert(qca.baudrate_done.done == split && qca.drop_ev_comp.done == split);
   assert(qca_recv(&hu, response, 7) == 7 && !qca.rx_skb && events == (unsigned)split - 1);
   qca_set_rx(&hu, true);
   assert(qca_recv(&hu, response, 7) == 7 && !qca.rx_skb && status == 1);
   assert(events == (unsigned)split && !live_skbs);
 }
 sem_init(&in_parser, 0, 0); sem_init(&resume_parser, 0, 0); sem_init(&disabling, 0, 0);
 pthread_t rx, off; pause_parser = true;
 pthread_create(&rx, NULL, receive, NULL); sem_wait(&in_parser);
 pthread_create(&off, NULL, power_off, NULL); sem_wait(&disabling);
 assert(!atomic_load(&disabled));
 sem_post(&resume_parser); pthread_join(rx, NULL); pthread_join(off, NULL);
 assert(atomic_load(&disabled) && !qca.rx_skb && !live_skbs);
 puts("QCA: old H4 failure reproduced; 6 truncation positions, RX gating, pending transactions and in-flight drain PASS");
}
''', pthread=True)


    def test_qca_real_power_off_rx_connection(self):
        path = 'drivers/bluetooth/hci_qca.c'
        qca = QCA.replace('bool rx_enabled; unsigned long flags;', 'bool rx_enabled; int hci_ibs_lock, wake_ack_pending; unsigned long flags;')
        qca = qca.replace('struct hci_dev *hdev; u8 alignment, padding;',
                          'struct hci_dev *hdev; struct qca_serdev *serdev; u8 alignment, padding;')
        suppliers = r'''
enum qca_btsoc_type { QCA_WCN3988,QCA_WCN3990,QCA_WCN3991,QCA_WCN3998,QCA_WCN6750,QCA_WCN6855,QCA_OTHER };
#define QCA_IBS_DISABLED 3
#define QCA_BT_OFF 4
#define QCA_POWER_OFF_FAILED 5
#define QCA_FW_INCOMPLETE 6
#define HCI_QUIRK_NON_PERSISTENT_SETUP 7
#define HCI_UART_PROTO_READY 0
#define BT_DBG(...) ((void)printf(__VA_ARGS__))
#define spin_lock_irqsave(l,f) do { (f)=0; assert(!(*(l))++); } while(0)
#define spin_unlock_irqrestore(l,f) do { (void)(f); assert((*(l))--==1); } while(0)
static void set_bit(int b,unsigned long *p) { *p|=1UL<<b; }
struct qca_power { void *pwrseq; };
struct qca_serdev { struct qca_power *bt_power; void *bt_en,*sw_ctrl; int dev; };
static enum qca_btsoc_type soc;
static int flushes,powerdowns;
static enum qca_btsoc_type qca_soc_type(struct hci_uart *hu) { return soc; }
static void *serdev_device_get_drvdata(void *s) { return s; }
static void qca_flush(struct hci_uart *hu) { assert(!hu->priv->rx_enabled && !hu->priv->rx_skb && !live_skbs); flushes++; }
static void host_set_baudrate(struct hci_uart *hu,int speed) { assert(!hu->priv->rx_enabled); }
static int qca_send_power_pulse(struct hci_uart *hu,bool on) { assert(!on && !hu->priv->rx_enabled); return 0; }
static int pwrseq_disable(void *p) { powerdowns++; return 0; }
static void clear_bit(int b,unsigned long *p) { *p&=~(1UL<<b); }
static bool hci_test_quirk(struct hci_dev *hdev,int quirk) { return true; }
static void qca_regulator_disable(struct qca_serdev *q) { powerdowns++; }
static void gpiod_set_value_cansleep(void *gpio,int value) { assert(!value); powerdowns++; }
static int gpiod_get_value_cansleep(void *gpio) { return 0; }
static void msleep(int delay) { }
'''
        functions = (function('net/bluetooth/hci_h4.c', 'h4_recv_skb', False) +
                     function('drivers/bluetooth/hci_h4.c', 'h4_recv_buf', False))
        functions += function(path,'qca_set_rx') + function(path,'qca_recv')
        power_off = function(path,'qca_power_off')
        main = r'''
int main(void) {
 const u8 response[]={4,0x0e,4,1,0x48,0xfc,1};
 struct qca_data data={0}; struct hci_uart hu={.priv=&data,.flags=1};
 struct qca_power power={0}; struct qca_serdev dev={.bt_power=&power,.bt_en=(void *)1};
 assert(!pthread_mutex_init(&data.rx_lock,NULL));
 for(int path=0;path<4;path++) {
   hu.serdev=path==0?NULL:&dev; power.pwrseq=path==3?(void *)1:NULL;
   soc=path==2?QCA_WCN6750:QCA_WCN3990;
   qca_set_rx(&hu,true);
   assert(qca_recv(&hu,response,6)==6 && data.rx_skb && live_skbs==1);
   data.flags=(1UL<<QCA_BAUDRATE_PENDING)|(1UL<<QCA_DROP_VENDOR_EVENT);
   qca_power_off(&hu);
   assert(!data.rx_enabled && !data.rx_skb && !live_skbs && flushes==path+1);
   assert(data.baudrate_status==-ESHUTDOWN && data.baudrate_done.done==path+1 && data.drop_ev_comp.done==path+1);
   assert(qca_recv(&hu,response,7)==7 && !live_skbs && !events);
   if(path) assert(test_bit(QCA_BT_OFF,&data.flags));
 }
 assert(powerdowns==4);
 puts("QCA real power_off -> RX revoke/drain/flush before GPIO, regulator or pwrseq PASS");
}
'''
        run_c(COMMON + qca + suppliers + functions + power_off + main)
        mutant = power_off.replace('qca_set_rx(hu, false);', '/* qca_set_rx(hu, false) removed */')
        self.assertNotEqual(mutant, power_off)
        run_c(COMMON + qca + suppliers + functions + mutant + main,
              assertion='!hu->priv->rx_enabled && !hu->priv->rx_skb && !live_skbs')
        print('QCA production power-off RX revocation deletion: rejected')

    def test_adapter_pdp_controls_serialized_sink_caps(self):
        path = "drivers/usb/typec/tcpm/tcpm.c"
        TYPES = r"""
#include <assert.h>
#include <errno.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

typedef uint8_t u8;
typedef uint16_t u16, __le16;
typedef uint32_t u32, __le32;
#define __packed __attribute__((packed))
        """

        SUPPLIERS = r"""
#define PDP "charging-adapter-pdp-milliwatt"
#define SINK_MODE_VBUS 1
#define SINK_MODE_BATT 2
#define MAX_NUM_FIXED_BATT 2
#define SKEDB_VER_1_0 1
#define PD_EXT_SINK_CAP_EXT 15
#define PD_HEADER(type, power, data, rev, id, count, ext) (count)
#define PD_EXT_HDR_LE(...) 0
#define TCPC_TX_SOP 0
#define cpu_to_le16(v) (v)
#define cpu_to_le32(v) (v)
#define min(a, b) ((a) < (b) ? (a) : (b))

struct pd_message {
    u16 header;
    struct { u16 header; u8 data[26]; } ext_msg;
};
struct pd_identifier { u16 vid, pid; u32 xid; };
struct tcpm_port {
    struct sink_caps_ext_data sink_caps_ext;
    struct pd_identifier pd_ident;
    bool self_powered;
    int fixed_batt_cnt, operating_snk_mw;
};
struct fwnode_handle {
    bool load_step, has_pdp;
    int count, error;
    u32 pdp;
};

static int sends;
static struct sink_caps_ext_msg wire;
static int bad_property_logs;
static void tcpm_log(struct tcpm_port *port, const char *format, ...)
{
    if (!strcmp(format, "Invalid %s"))
        bad_property_logs++;
}

static bool fwnode_property_present(struct fwnode_handle *node, const char *name)
{
    return !strcmp(name, PDP) && node->has_pdp;
}
static int fwnode_property_count_u32(struct fwnode_handle *node, const char *name)
{
    return node->has_pdp ? node->count : -EINVAL;
}
static int fwnode_property_read_u32(struct fwnode_handle *node, const char *name, u32 *val)
{
    if (!strcmp(name, "sink-load-step")) {
        if (!node->load_step)
            return -EINVAL;
        *val = 500;
        return 0;
    }
    if (!node->has_pdp || node->error)
        return node->error ?: -EINVAL;
    *val = node->pdp;
    return 0;
}
static int fwnode_property_read_u16(struct fwnode_handle *node, const char *name, u16 *val)
{
    return -EINVAL;
}
static int fwnode_property_read_u8(struct fwnode_handle *node, const char *name, u8 *val)
{
    return -EINVAL;
}
static void tcpm_parse_snk_pdos(struct tcpm_port *port)
{
    port->sink_caps_ext.spr_max_pdp = 36;
}
static void tcpm_get_fixed_batt(struct tcpm_port *port) {}
static int count_chunked_data_objs(int size) { return (size + 2 + 3) / 4; }
static int tcpm_pd_transmit(struct tcpm_port *port, int type, const struct pd_message *msg)
{
    sends++;
    memcpy(&wire, msg->ext_msg.data, sizeof(wire));
    return 0;
}
        """

        MAIN = r"""
static void expect(struct fwnode_handle *node, bool self_powered, int mw,
                   int expected_pdp, int expected_logs, const char *name)
{
    struct tcpm_port port = { .self_powered = self_powered, .operating_snk_mw = mw };
    int ret;

    sends = bad_property_logs = 0;
    tcpm_fw_get_sink_caps_ext(&port, node);
    ret = tcpm_pd_send_sink_cap_ext(&port);
    if (expected_pdp < 0) {
        if (ret != -EOPNOTSUPP || sends || bad_property_logs != expected_logs)
            fprintf(stderr, "%s: ret=%d sends=%d logs=%d\n",
                    name, ret, sends, bad_property_logs);
        assert(ret == -EOPNOTSUPP && !sends && bad_property_logs == expected_logs);
    } else {
        assert(ret == 0 && sends == 1 && !bad_property_logs);
        assert(wire.spr_op_pdp == expected_pdp && wire.spr_min_pdp == mw / 1000);
        assert(wire.spr_max_pdp == 36 && wire.load_step == node->load_step);
    }
}

int main(void)
{
    struct fwnode_handle node = { .load_step = true };
    expect(&node, true, 0, -1, 0, "load step only");
    node.load_step = false;
    expect(&node, true, 0, -1, 0, "both properties missing");
    expect(&node, false, 18000, 18, 0, "batteryless sink");
    node.has_pdp = true;
    node.count = 1;
    node.pdp = 18000;
    expect(&node, true, 15000, 18, 0, "explicit adapter");
    expect(&node, true, 20000, -1, 0, "adapter below minimum");
    node.count = 2;
    expect(&node, true, 0, -1, 1, "malformed array");
    node.count = 1;
    node.error = -EPROTO;
    expect(&node, true, 0, -1, 1, "malformed scalar");
    node.error = 0;
    node.pdp = 274000;
    expect(&node, true, 0, -1, 1, "out of range before conversion");
    return 0;
}
        """
        declarations = []
        for source_path, name in ((path, "sink_caps_ext_data"),
                                  ("include/linux/usb/pd.h", "sink_caps_ext_msg")):
            source = (ROOT / source_path).read_text()
            declarations.append(re.search(rf"^struct {name} \{{[^}}]+\}}[^;]*;",
                                          source, re.MULTILINE)[0])
        run_c("\n".join([TYPES, *declarations, SUPPLIERS,
                                 function(path, "tcpm_fw_get_sink_caps_ext"),
                                 function(path, "tcpm_pd_send_sink_cap_ext"), MAIN]))


    def test_gpi_remove(self):
        path = "drivers/dma/qcom/gpi.c"
        run_c(COMMON + GPI + function(path, "gpi_quarantine") +
              function(path, "gpi_send_cmd") +
              function(path, "gpi_stop_chan") + function(path, "gpi_drain_callbacks") +
              function(path, "gpi_stop_channels") + function(path, "gpi_unprepare") + r'''
#include <pthread.h>
#include <semaphore.h>
static bool provider, dma_registered, hold_ref;
static sem_t waiting_ref, released_ref;
static int freed_configs, freed_channels, device_refs;
static void get_device(struct device *dev) { assert(dev); device_refs++; }
static void complete(struct completion *c) { c->done++; if (hold_ref) sem_post(&released_ref); }
#define container_of(p,t,m) ((t *)((char *)(p) - __builtin_offsetof(t,m)))
static void gpi_release(struct dma_device *d);
static void of_dma_controller_free(void *node) { assert(provider); provider = false; }
static void dma_async_device_unregister(struct dma_device *d) {
 assert(!provider && dma_registered); dma_registered = false; if (!hold_ref) gpi_release(d);
}
static void wait_for_completion(struct completion *c) {
 if (hold_ref) { sem_post(&waiting_ref); sem_wait(&released_ref); }
 assert(c->done);
}
static void vchan_synchronize(struct virt_dma_chan *vc) { tasklet_kill(&vc->task); }
static unsigned int discarded[2];
static void gpi_reset_chan(struct gchan *c) {
    assert(!c->gpii->gchan[0].started && !c->gpii->gchan[1].started);
    assert(c->vc.task && c->gpii->ev_task);
    discarded[c->chid]++;
}

static void vchan_free_chan_resources(struct virt_dma_chan *vc) {
 assert(!provider && !dma_registered && vc->task == 1);
 if (vc->resources) { freed_channels++; vc->resources = false; }
}
#define kfree(p) do { if (p) freed_configs++; } while (0)
''' + function(path, "gpi_free_chan_memory") + function(path, "gpi_release") + function(path, "gpi_remove") + r'''
static void setup(struct platform_device *pdev, struct gpi_dev *dev, struct gpii *instances) {
 memset(instances, 0, sizeof(*instances) * 3);
 dev->gpiis = instances; dev->max_gpii = 3; dev->gpii_mask = BIT(2);
 pdev->data = dev; dev->dev = &pdev->dev; dev->removing = dev->retain_region = false; dev->released.done = 0;
 struct gpii *g = &instances[2]; current = g;
 g->gpi_dev = dev; g->configured_irq = true; g->ev_ring.configured = true;
 g->ev_allocated = true; g->pm_state = ACTIVE_STATE; hw_ev = true;
 for (int i = 0; i < 2; i++) {
   g->gchan[i].gpii = g; g->gchan[i].chid = i;
   g->gchan[i].allocated = g->gchan[i].started = true;
   g->gchan[i].vc.resources = true;
   g->gchan[i].ch_ring.configured = true; g->gchan[i].config = (void *)1;
   hw_ch[i] = true;
 }
 steps = fail_at = freed_configs = freed_channels = device_refs = irq_depth = irq_enables = 0;
 provider = dma_registered = true; allow_live_irq_teardown = false; hold_ref = false;
}
static void *remove_thread(void *p) { gpi_remove(p); return NULL; }
int main(void) {
 struct platform_device pdev = {}; struct gpi_dev dev = {}; struct gpii instances[3];
 for (int cycle = 0; cycle < 2; cycle++) {
   setup(&pdev, &dev, instances); struct gpii *g = &instances[2];
   if (cycle) {
     g->pm_state = PAUSE_STATE;
     g->irq_paused = true;
     disable_irq(g->irq);
   }
   gpi_remove(&pdev);
   assert(!provider && !dma_registered && freed_channels == 2 && freed_configs == 2);
   assert(!device_refs && !dev.retain_region);
   assert(g->pm_state == DISABLE_STATE && !g->configured_irq && !g->ev_ring.configured);
   assert(!g->gchan[0].ch_ring.configured && !g->gchan[1].ch_ring.configured);
   assert(irq_enables == cycle && !instances[0].ev_task && !instances[1].ev_task);
 }
 setup(&pdev, &dev, instances); hold_ref = true;
 sem_init(&waiting_ref, 0, 0); sem_init(&released_ref, 0, 0);
 pthread_t remover; pthread_create(&remover, NULL, remove_thread, &pdev);
 sem_wait(&waiting_ref);
 assert(!provider && !dma_registered && !freed_channels && instances[2].configured_irq);
 gpi_release(&dev.dma_device); pthread_join(remover, NULL);
 assert(freed_channels == 2 && !instances[2].ev_ring.configured);
 setup(&pdev, &dev, instances); fail_at = 2;
 /* A broken reset must not cause DMA-visible memory to be freed. */
 allow_live_irq_teardown = true;
 gpi_remove(&pdev);
 assert(!provider && !dma_registered && !instances[2].configured_irq);
 assert(instances[2].ev_ring.configured && instances[2].gchan[1].ch_ring.configured);
 assert(instances[2].ev_task && !freed_channels);
 assert(dev.retain_region && device_refs == 1);
 puts("GPI remove: registry revocation, simulated reference release, "
      "active/paused teardown, repeat lifecycle and timeout retention PASS");
}
''', pthread=True)

    def test_pd_rx_disable_and_read_failures(self):
        path = "drivers/usb/typec/tcpm/qcom/qcom_pmic_typec_pdphy.c"
        run_c(COMMON + PD + function(path, "qcom_pmic_typec_pdphy_pd_receive") +
              function(path, "qcom_pmic_typec_pdphy_set_pd_rx") + r'''
int main(void) {
    struct pmic_typec_pdphy phy = {};
    struct pmic_typec tcpm = { &phy };
    struct tcpc_dev tcpc = { &tcpm };
    unsigned failures[] = { USB_PDPHY_RX_SIZE_REG, USB_PDPHY_RX_STATUS_REG,
                            USB_PDPHY_RX_BUFFER_REG };
    for (unsigned i = 0; i < 3; i++) {
        fail_read = failures[i];
        assert(!qcom_pmic_typec_pdphy_set_pd_rx(&tcpc, true));
        qcom_pmic_typec_pdphy_pd_receive(&phy);
        assert(ack == 0 && !delivered);
        assert(!qcom_pmic_typec_pdphy_set_pd_rx(&tcpc, false));
        unsigned old_reads = reads, old_writes = writes;
        qcom_pmic_typec_pdphy_pd_receive(&phy);
        assert(ack == 1 && !delivered && reads == old_reads && writes == old_writes);
    }
    fail_read = 0;
    assert(!qcom_pmic_typec_pdphy_set_pd_rx(&tcpc, true));
    qcom_pmic_typec_pdphy_pd_receive(&phy);
    assert(delivered == 1);
    fail_write = true;
    assert(qcom_pmic_typec_pdphy_set_pd_rx(&tcpc, false) == -EIO);
    assert(phy.pd_rx_enabled);
    fail_write = false;
    assert(!qcom_pmic_typec_pdphy_set_pd_rx(&tcpc, false));
    fail_write = true;
    assert(qcom_pmic_typec_pdphy_set_pd_rx(&tcpc, true) == -EIO);
    assert(!phy.pd_rx_enabled && ack == 1);
    puts("PD: 3 read faults x both RX/disable orders, valid RX and failed toggles PASS");
}
''')

    def test_pd_rx_acknowledgement_fault_recovers_the_phy(self):
        path = "drivers/usb/typec/tcpm/qcom/qcom_pmic_typec_pdphy.c"
        functions = '\n'.join(function(path, name) for name in (
            'qcom_pmic_typec_pdphy_clear_tx_control_reg',
            'qcom_pmic_typec_pdphy_pd_transmit_payload',
            'qcom_pmic_typec_pdphy_pd_receive', 'qcom_pmic_typec_pdphy_set_pd_rx'))
        run_c(COMMON + PD + functions + r'''
int main(void) {
    struct pmic_typec_pdphy phy = { .pd_rx_enabled = true };
    struct pmic_typec tcpm = { &phy };
    struct tcpc_dev tcpc = { &tcpm };
    struct pd_message msg = {};
    phy.tcpm_port = &phy;
    for (int valid = 0; valid <= 1; valid++) {
        unsigned old_writes = writes;
        ack = 1; ack_failures = 1; rx_size = valid ? 1 : 0;
        qcom_pmic_typec_pdphy_pd_receive(&phy);
        assert(ack == 0 && writes == old_writes + 2 && delivered == valid && !recoveries);
        assert(!qcom_pmic_typec_pdphy_pd_transmit_payload(&phy, TCPC_TX_SOP, &msg, 0));
        assert(tx_control & TX_CONTROL_SEND_MSG);
    }
    ack = 1; fail_write = true;
    unsigned old_writes = writes;
    qcom_pmic_typec_pdphy_pd_receive(&phy);
    assert(writes == old_writes + 3 && recoveries == 1 && delivered == 1);
    assert(qcom_pmic_typec_pdphy_pd_transmit_payload(&phy, TCPC_TX_SOP, &msg, 0) == -EBUSY);
    fail_write = false;
    assert(!qcom_pmic_typec_pdphy_set_pd_rx(&tcpc, false));
    old_writes = writes;
    qcom_pmic_typec_pdphy_pd_receive(&phy);
    assert(writes == old_writes && recoveries == 1 && delivered == 1);
    assert(!qcom_pmic_typec_pdphy_set_pd_rx(&tcpc, true));
    assert(!qcom_pmic_typec_pdphy_pd_transmit_payload(&phy, TCPC_TX_SOP, &msg, 0));
}
''')


if __name__ == "__main__":
    unittest.main(verbosity=2)
