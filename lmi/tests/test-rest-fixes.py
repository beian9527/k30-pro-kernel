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


def check_apr_rx_lifetime():
    path = "drivers/soc/qcom/apr.c"
    run_c(COMMON + r'''
#include <stdlib.h>
struct device { void *data; };
struct rpmsg_device { struct device dev; };
struct list_head { unsigned int count; };
struct work_struct { unsigned int pending; };
struct workqueue_struct { bool destroyed; };
struct packet_router {
    struct device *dev;
    struct list_head rx_list;
    struct work_struct rx_work;
    struct workqueue_struct *rxwq;
    int rx_lock;
    int svcs_idr;
    int svcs_srcu;
    void *pdr;
    bool rx_enabled;
};
struct apr_rx_buf {
    struct list_head node;
    int len;
    unsigned char buf[];
};
static int apr_rx_lock, lock_depth;
static struct rpmsg_device rpdev;
static char header[20];
#define APR_HDR_SIZE sizeof(header)
#define WRITE_ONCE(x, v) ((x) = (v))
#define GFP_ATOMIC 0
#define kzalloc_flex(x, member, n, flags) calloc(1, sizeof(x) + (n))
#define kfree free
#define spin_lock_irqsave(lock, flags) do { (flags) = 0; assert(!lock_depth++); } while (0)
#define spin_unlock_irqrestore(lock, flags) do { (void)(flags); assert(--lock_depth == 0); } while (0)
static void *dev_get_drvdata(struct device *dev) { return dev->data; }
static void dev_set_drvdata(struct device *dev, void *data) { dev->data = data; }
static void list_add_tail(struct list_head *node, struct list_head *list) {
    assert(lock_depth);
    list->count++;
    free(node);
}
static void queue_work(struct workqueue_struct *wq, struct work_struct *work) {
    assert(lock_depth && !wq->destroyed);
    work->pending++;
}
static void flush_work(struct work_struct *work) { work->pending = 0; }
static void idr_destroy(int *idr) {}
static void cleanup_srcu_struct(int *srcu) {}
static void destroy_workqueue(struct workqueue_struct *wq) {
    assert(!wq->destroyed);
    wq->destroyed = true;
}
''' + function(path, "apr_callback") + r'''
static void pdr_handle_release(void *pdr) {
    assert(apr_callback(&rpdev, header, sizeof(header), NULL, 0) == -ENODEV);
}
static int apr_remove_device(struct device *dev, void *path) { return 0; }
static void device_for_each_child(struct device *dev, void *path,
                                  int (*remove)(struct device *, void *)) {
    struct packet_router *apr = dev_get_drvdata(dev);
    assert(apr->rx_work.pending == 0);
    assert(apr_callback(&rpdev, header, sizeof(header), NULL, 0) == -ENODEV);
}
''' + function(path, "apr_remove") + r'''
int main(void) {
    struct workqueue_struct wq = {};
    struct packet_router apr = { .dev = &rpdev.dev, .rxwq = &wq, .rx_enabled = true };

    assert(apr_callback(&rpdev, header, sizeof(header), NULL, 0) == -ENODEV);
    dev_set_drvdata(&rpdev.dev, &apr);
    assert(apr_callback(&rpdev, header, sizeof(header), NULL, 0) == 0);
    assert(apr.rx_work.pending == 1);
    apr_remove(&rpdev);
    assert(wq.destroyed && !dev_get_drvdata(&rpdev.dev));
    assert(apr_callback(&rpdev, header, sizeof(header), NULL, 0) == -ENODEV);
    assert(!apr.rx_work.pending && apr.rx_list.count == 1);
}
''')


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
 bool allocated, started, resources_allocated; void *ch_cmd_reg, *ch_cntxt_base_reg; };
struct device { void *of_node; };
struct dma_device {};
struct completion { int done; };
#define READ_ONCE(v) (v)
#define WRITE_ONCE(v, x) ((v) = (x))
struct gpi_dev { struct device *dev; struct completion released; bool removing; int ev_factor, max_gpii; u32 gpii_mask;
 struct gpii *gpiis; struct dma_device dma_device; };
struct platform_device { struct device dev; struct gpi_dev *data; };
#define platform_get_drvdata(p) ((p)->data)
#define BIT(i) (1U << (i))
struct gpii { struct gpi_dev *gpi_dev; struct gchan gchan[2]; struct gpi_ring ev_ring;
 enum gpi_pm_state pm_state; int pm_lock, ctrl_lock, ev_task, irq;
 struct completion cmd_completion;
 enum gpi_cmd gpi_cmd; bool ev_allocated, configured_irq, irq_paused;
 u32 cmd_chid, cmd_state, gpii_id; void *ev_cmd_reg, *regs, *ev_cntxt_base_reg; };
#define to_gchan(p) ((struct gchan *)((char *)(p) - __builtin_offsetof(struct gchan, chan)))
static struct gpii *current;
static int steps, fail_at, fail_cleanup_at, ring_allocs, fail_ring, fail_irq;
static int trace_cmd[128], trace_ch[128], count[7][3];
static u32 last_ch;
static bool hw_ch[2], hw_ev, allow_live_irq_teardown;
static int irq_depth, irq_enables;
static void (*deliver_control_irq)(struct gpii *g);
static void (*clear_control_irq)(struct gpii *g, void *addr, u32 sources);
static void enable_irq(int irq) { assert(irq_depth == 1); irq_depth--; irq_enables++; }
static void disable_irq(int irq) { assert(!irq_depth); irq_depth++; }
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
 if (irq_depth || steps == fail_at || steps == fail_cleanup_at) return 0;
 if (deliver_control_irq) {
   deliver_control_irq(current);
   return p->done;
 }
 int c = current->gpi_cmd;
 current->cmd_state = gpi_cmd_info[c].state;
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
 if (fail_irq) return -EIO;
 g->configured_irq = true; g->ev_task = 0; return 0;
}
static void gpi_disable_interrupts(struct gpii *g) {
 if (!allow_live_irq_teardown) assert(!hw_ev && !hw_ch[0] && !hw_ch[1]);
 g->configured_irq = false;
}
static void tasklet_kill(int *p) { *p = 1; }
static void gpi_free_chan_memory(struct gchan *gchan);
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
    def test_apr_rx_lifetime(self):
        check_apr_rx_lifetime()

    def test_gpr_packet_lengths(self):
        path = "drivers/soc/qcom/apr.c"
        run_c(COMMON + r'''
struct gpr_hdr {
    unsigned int version : 4, hdr_size : 4, pkt_size : 24;
    u32 domain, src_port, dest_port, token;
};
struct gpr_resp_pkt { struct gpr_hdr hdr; void *payload; int payload_size; };
struct apr_rx_buf { int len; unsigned char buf[32]; };
typedef int (*gpr_port_cb)(const struct gpr_resp_pkt *, void *, int);
struct pkt_router_svc { gpr_port_cb callback; void *priv; };
struct packet_router { struct pkt_router_svc *svcs_idr; int svcs_lock, svcs_srcu; };
#define GPR_PKT_VER 0
#define GPR_PKT_HEADER_WORD_SIZE 5
#define GPR_PKT_HEADER_BYTE_SIZE 20
#define spin_lock_irqsave(lock, flags) ((flags) = 0)
#define spin_unlock_irqrestore(lock, flags) ((void)(flags))
static int srcu_read_lock(int *srcu) { return 0; }
static void srcu_read_unlock(int *srcu, int idx) {}
static struct pkt_router_svc *idr_find(struct pkt_router_svc **idr, u32 id) {
    return *idr;
}
''' + function(path, "gpr_do_rx_callback") + r'''
static int delivered, expected_size;
static void *expected_payload;
static int receive(const struct gpr_resp_pkt *resp, void *priv, int op) {
    assert(resp->payload_size == expected_size);
    assert(resp->payload == expected_payload);
    delivered++;
    return 0;
}
int main(void) {
    struct pkt_router_svc svc = { .callback = receive };
    struct packet_router gpr = { .svcs_idr = &svc };
    struct apr_rx_buf packet = { .len = 20 };
    struct gpr_hdr *hdr = (void *)packet.buf;

    hdr->pkt_size = 20;
    hdr->hdr_size = 6;
    assert(gpr_do_rx_callback(&gpr, &packet) == -EINVAL && !delivered);
    hdr->hdr_size = 5;
    assert(!gpr_do_rx_callback(&gpr, &packet) && delivered == 1);
    packet.len = 24;
    assert(gpr_do_rx_callback(&gpr, &packet) == -EINVAL && delivered == 1);
    hdr->pkt_size = 24;
    hdr->hdr_size = 6;
    assert(!gpr_do_rx_callback(&gpr, &packet) && delivered == 2);
    packet.len = hdr->pkt_size = 28;
    expected_size = 4;
    expected_payload = packet.buf + 24;
    assert(!gpr_do_rx_callback(&gpr, &packet) && delivered == 3);
    packet.len = 19;
    assert(gpr_do_rx_callback(&gpr, &packet) == -EINVAL && delivered == 3);
}
''')

    def test_apr_route_registration(self):
        path = "drivers/soc/qcom/apr.c"
        run_c(COMMON + r'''
#include <stddef.h>
#include <stdlib.h>
struct device_node { int property_error; };
struct device {
    struct device *parent;
    struct device_node *of_node;
    void *data, *bus, *driver;
    void (*release)(struct device *);
};
struct packet_router;
struct pkt_router_svc {
    unsigned id;
    struct packet_router *pr;
    struct device *dev;
    void *priv;
    int lock;
};
struct apr_device {
    struct device dev;
    struct pkt_router_svc svc;
    const char *service_path;
    unsigned svc_id, domain_id;
    char name[32];
};
struct packet_router { struct pkt_router_svc *svcs_idr; int svcs_lock, svcs_srcu, type; };
enum { PR_TYPE_APR, PR_TYPE_GPR };
#define APR_NAME_SIZE 32
#define GFP_ATOMIC 0
#define kzalloc_obj(x) (live++, calloc(1, sizeof(x)))
#define kfree(x) (live--, free(x))
#define spin_lock_init(x) ((void)(x))
#define spin_lock(x) ((void)(x))
#define spin_unlock(x) ((void)(x))
#define dev_get_drvdata(dev) ((dev)->data)
#define dev_info(...) ((void)0)
#define dev_name(dev) "service"
#define to_apr_device(p) ((struct apr_device *)((char *)(p) - offsetof(struct apr_device, dev)))
static int live, nodes, add_error, name_error, idr_error, aprbus;
static struct device *added;
static struct device_node *of_node_get(struct device_node *np) { nodes++; return np; }
static void of_node_put(struct device_node *np) { assert(np); nodes--; }
static int of_property_read_string_index(struct device_node *np, const char *name,
                                         int idx, const char **path) {
    if (!np->property_error)
        *path = "audio";
    return np->property_error;
}
static void device_initialize(struct device *dev) {}
static int dev_set_name(struct device *dev, const char *format, ...) { return name_error; }
static void put_device(struct device *dev) { dev->release(dev); }
static int device_add(struct device *dev) {
    if (!add_error)
        added = dev;
    return add_error;
}
static int device_register(struct device *dev) { return device_add(dev); }
static int idr_alloc(struct pkt_router_svc **idr, struct pkt_router_svc *svc,
                     int start, int end, int flags) {
    if (idr_error || *idr)
        return idr_error ? idr_error : -ENOSPC;
    *idr = svc;
    return start;
}
static void idr_remove(struct pkt_router_svc **idr, int id) { *idr = NULL; }
static void synchronize_srcu(int *srcu) {}
''' + function(path, "apr_dev_release") + function(path, "apr_add_device") + r'''
int main(void) {
    struct packet_router apr = {};
    struct device dev = { .data = &apr };
    struct device_node node = {};
    add_error = -EIO;
    assert(apr_add_device(&dev, &node, 1, 0) == -EIO);
    assert(!apr.svcs_idr && !live && !nodes);
    add_error = 0;
    idr_error = -ENOMEM;
    assert(apr_add_device(&dev, &node, 1, 0) == -ENOMEM);
    assert(!apr.svcs_idr && !live && !nodes);
    idr_error = 0;
    name_error = -ENOMEM;
    assert(apr_add_device(&dev, &node, 1, 0) == -ENOMEM);
    assert(!apr.svcs_idr && !live && !nodes);
    name_error = 0;
    node.property_error = -EILSEQ;
    assert(apr_add_device(&dev, &node, 1, 0) == -EILSEQ);
    assert(!apr.svcs_idr && !live && !nodes);
    node.property_error = -EINVAL;
    assert(!apr_add_device(&dev, &node, 1, 0));
    assert(apr.svcs_idr && live == 1 && nodes == 1);
    assert(apr_add_device(&dev, &node, 1, 0) == -ENOSPC);
    assert(apr.svcs_idr == &to_apr_device(added)->svc && live == 1 && nodes == 1);
    idr_remove(&apr.svcs_idr, 1);
    put_device(added);
    assert(!live && !nodes);
}
''')

    def test_apr_route_binding(self):
        path = "drivers/soc/qcom/apr.c"
        run_c(COMMON + r'''
#include <stddef.h>
struct apr_hdr { unsigned hdr_field, pkt_size, src_domain, dest_domain,
                 src_svc, dest_svc; };
struct apr_resp_pkt { struct apr_hdr hdr; int payload_size; void *payload; };
struct apr_rx_buf { int len; struct apr_hdr buf[1]; };
struct apr_device;
struct apr_driver {
    int (*probe)(struct apr_device *);
    void (*remove)(struct apr_device *);
    void (*quiesce)(struct apr_device *);
    int (*callback)(struct apr_device *, const struct apr_resp_pkt *);
    void *gpr_callback;
};
struct device { struct apr_driver *driver; struct device *parent; void *data; };
struct packet_router;
struct pkt_router_svc { int id; struct device *dev; void *callback; };
struct apr_device { struct device dev; struct pkt_router_svc svc;
                    const struct apr_driver *driver; bool service_down; };
struct packet_router { struct device *dev; struct pkt_router_svc *svcs_idr;
                       int svcs_lock, svcs_srcu; bool rx_enabled; };
#define container_of(p, t, m) ((t *)((char *)(p) - offsetof(t, m)))
#define to_apr_device(p) container_of(p, struct apr_device, dev)
#define svc_to_apr_device(p) container_of(p, struct apr_device, svc)
#define to_apr_driver(p) (p)
#define APR_HDR_SIZE sizeof(struct apr_hdr)
#define APR_HDR_FIELD_SIZE_BYTES(f) APR_HDR_SIZE
#define APR_HDR_FIELD_MT(f) 0
#define APR_HDR_FIELD_VER(f) 0
#define APR_PKT_VER 0
#define APR_MSG_TYPE_MAX 4
#define APR_DOMAIN_MAX 8
#define APR_SVC_MAX 16
#define READ_ONCE(x) (x)
#define spin_lock(x) ((void)(x))
#define spin_unlock(x) ((void)(x))
#define spin_lock_irqsave(lock, flags) ((flags) = 0)
#define spin_unlock_irqrestore(lock, flags) ((void)(flags))
#define dev_get_drvdata(dev) ((dev)->data)
static struct pkt_router_svc *idr_find(struct pkt_router_svc **idr, int id) {
    return *idr && (*idr)->id == id ? *idr : NULL;
}
static void idr_remove(struct pkt_router_svc **idr, int id) { *idr = NULL; }
static int srcu_read_lock(int *srcu) { (*srcu)++; return 0; }
static void srcu_read_unlock(int *srcu, int idx) { (*srcu)--; }
static int drained;
static void synchronize_srcu(int *srcu) { assert(!*srcu); drained++; }
''' + function(path, "apr_do_rx_callback") + function(path, "apr_device_probe") +
              function(path, "apr_device_remove") + r'''
static struct packet_router apr;
static struct apr_rx_buf packet = { .len = APR_HDR_SIZE, .buf = {{ .pkt_size = APR_HDR_SIZE }} };
static int delivered, probe_status, quiesced;
static int callback(struct apr_device *adev, const struct apr_resp_pkt *resp) {
    assert(apr.svcs_srcu == 1 && resp->payload == NULL);
    delivered++;
    return 0;
}
static int probe(struct apr_device *adev) {
    assert(apr_do_rx_callback(&apr, &packet) == -EINVAL);
    return probe_status;
}
static void quiesce(struct apr_device *adev) {
    assert(apr_do_rx_callback(&apr, &packet) == 0);
    quiesced++;
}
static void remove_device(struct apr_device *adev) {
    assert(drained && apr_do_rx_callback(&apr, &packet) == -EINVAL);
}
int main(void) {
    struct apr_driver driver = { .probe = probe, .remove = remove_device, .quiesce = quiesce,
                                 .callback = callback };
    struct device parent = { .driver = &driver, .data = &apr };
    struct apr_device adev = { .dev = { .parent = &parent, .driver = &driver },
                               .svc = { .dev = &parent } };
    apr.dev = &parent;
    apr.rx_enabled = true;
    apr.svcs_idr = &adev.svc;
    probe_status = -EAGAIN;
    assert(apr_device_probe(&adev.dev) == -EAGAIN);
    assert(apr_do_rx_callback(&apr, &packet) == -EINVAL && !delivered);
    probe_status = 0;
    assert(!apr_device_probe(&adev.dev));
    assert(!apr_do_rx_callback(&apr, &packet) && delivered == 1);
    apr_device_remove(&adev.dev);
    assert(quiesced == 1 && delivered == 2);
    assert(apr.svcs_idr == &adev.svc);
    assert(!apr_device_probe(&adev.dev));
    assert(!apr_do_rx_callback(&apr, &packet) && delivered == 3);
    adev.service_down = true;
    apr_device_remove(&adev.dev);
    assert(quiesced == 1 && delivered == 3);
    adev.service_down = false;
    apr.rx_enabled = false;
    assert(!apr_device_probe(&adev.dev));
    apr_device_remove(&adev.dev);
    assert(quiesced == 1 && delivered == 3);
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

    def test_apr_callback_remove_barrier(self):
        # APR was restored upstream, so no generic SRCU barrier remains.
        # Exercise the actual AFE-side callback/remove lock and drvdata revoke.
        import importlib
        media = importlib.import_module("test-media-fixes")
        shim, remove, callback, table = media.afe_remove_fixture()
        shim = shim.replace('int response_lock,port_list_lock,wait;',
                            'pthread_mutex_t response_lock,port_list_lock; int wait;')
        shim = shim.replace('static int q6afe_callback_lock, cancellations,children_removed,frees,completions;', r'''
static pthread_mutex_t q6afe_callback_lock = PTHREAD_MUTEX_INITIALIZER;
static int cancellations, children_removed, frees, completions;
static sem_t callback_entered, resume_callback, removal_waiting;
static _Thread_local bool removing_thread, callback_lock_held;
static atomic_bool removed;
static bool pause_callback = true;
static void lock_spin(pthread_mutex_t *lock) {
    if (lock == &q6afe_callback_lock && removing_thread) sem_post(&removal_waiting);
    assert(!pthread_mutex_lock(lock));
    if (lock == &q6afe_callback_lock) callback_lock_held = true;
}
static void unlock_spin(pthread_mutex_t *lock) {
    if (lock == &q6afe_callback_lock) callback_lock_held = false;
    assert(!pthread_mutex_unlock(lock));
}
''')
        start = shim.index('#define spin_lock_irqsave(')
        end = shim.index('static void mutex_lock(', start)
        shim = shim[:start] + r'''
#define spin_lock_irqsave(l,f) do { (f)=0; lock_spin(l); } while(0)
#define spin_unlock_irqrestore(l,f) do { (void)(f); unlock_spin(l); } while(0)
#define spin_lock(l) lock_spin(l)
#define spin_unlock(l) unlock_spin(l)
''' + shim[end:]
        shim = shim.replace('assert(q6afe_callback_lock);', 'assert(callback_lock_held);')
        shim = shim.replace('{ completions++; }', r'''{
    assert(callback_lock_held && !atomic_load(&removed)); completions++;
    if (pause_callback) {
        pause_callback=false; sem_post(&callback_entered); sem_wait(&resume_callback);
    }
}''')
        prefix = '#include <stdatomic.h>\n' + shim
        main = r'''
static struct apr_device adev;
static void *receive(void *arg) {
    struct aprv2_ibasic_rsp_result_t result={0};
    struct apr_resp_pkt packet={.hdr={.opcode=APR_BASIC_RSP_RESULT},
        .payload=&result,.payload_size=sizeof(result)};
    assert(!qcom_q6afe_driver.callback(&adev,&packet)); return NULL;
}
static void *remove_service(void *arg) {
    removing_thread=true; qcom_q6afe_driver.remove(&adev); removed=true; return NULL;
}
int main(void) {
    struct q6afe afe={0}; adev.dev.data=&afe; active_afe=&afe; active_dev=&adev.dev;
    INIT_LIST_HEAD(&afe.port_list); INIT_LIST_HEAD(&afe.late_votes);
    sem_init(&callback_entered,0,0); sem_init(&resume_callback,0,0); sem_init(&removal_waiting,0,0);
    pthread_t rx, rm; assert(!pthread_create(&rx,NULL,receive,NULL)); sem_wait(&callback_entered);
    assert(!pthread_create(&rm,NULL,remove_service,NULL)); sem_wait(&removal_waiting);
    assert(!atomic_load(&removed) && !cancellations && completions==1);
    sem_post(&resume_callback);
    assert(!pthread_join(rx,NULL)); assert(!pthread_join(rm,NULL));
    assert(atomic_load(&removed) && !adev.dev.data && cancellations==2 && children_removed==1);
    assert(afe.stopping && completions==1);
    receive(NULL); assert(completions==1);
    puts("real AFE callback blocks remove, revoke excludes late delivery; no APR-wide SRCU claim PASS");
}
'''
        run_c(prefix + remove + callback + table + main, pthread=True)
        mutant = remove.replace('dev_set_drvdata(dev, NULL);', '')
        self.assertNotEqual(mutant, remove)
        run_c(prefix + mutant + callback + table + main, pthread=True,
              assertion='atomic_load(&removed) && !adev.dev.data && '
                        'cancellations==2 && children_removed==1')
        print('AFE remove without drvdata revocation: same lifecycle oracle rejected')
        mutant = callback.replace('spin_lock_irqsave(&q6afe_callback_lock, flags);', '(void)flags;')
        self.assertNotEqual(mutant, callback)
        run_c(prefix + remove + mutant + table + main, pthread=True,
              assertion='callback_lock_held && !atomic_load(&removed)')
        print('AFE callback without lifetime lock: same barrier oracle rejected')
        # Keep the original unbound-service route-withdrawal oracle. AFE's
        # callback lock cannot substitute for APR's service-registry lifetime.
        # apr_add_device() publishes its IDR entry before device_register(),
        # so a registered service with no bound driver is a reachable state.
        route = COMMON + r'''
#include <stddef.h>
#include <string.h>
#define container_of(p,t,m) ((t *)((char *)(p)-offsetof(t,m)))
struct apr_device;
struct apr_driver { void (*remove)(struct apr_device *); void (*quiesce)(struct apr_device *); };
struct device { struct apr_driver *driver; struct device *parent; void *data; };
struct pkt_router_svc { int id; void *callback; };
struct apr_device { struct device dev; struct pkt_router_svc svc; const char *service_path;
                    const struct apr_driver *driver; bool service_down; };
struct packet_router { int svcs_lock, svcs_srcu; struct pkt_router_svc *svcs_idr; bool rx_enabled; };
#define READ_ONCE(x) (x)
#define WRITE_ONCE(x, v) ((x) = (v))
#define to_apr_device(p) container_of(p,struct apr_device,dev)
#define to_apr_driver(p) (p)
#define dev_get_drvdata(p) ((p)->data)
#define spin_lock(l) ((void)(l))
#define spin_unlock(l) ((void)(l))
static unsigned unregistered;
static struct pkt_router_svc *idr_find(struct pkt_router_svc **idr, int id) {
    return *idr && (*idr)->id == id ? *idr : NULL;
}
static void idr_remove(struct pkt_router_svc **idr,int id) { *idr=NULL; }
static void synchronize_srcu(int *srcu) { assert(!*srcu); }
static void device_unregister(struct device *dev);
'''
        route += function("drivers/soc/qcom/apr.c", "apr_device_remove") + r'''
static void device_unregister(struct device *dev) {
    if (dev->driver) apr_device_remove(dev);
    unregistered++;
}
'''
        route += function("drivers/soc/qcom/apr.c", "apr_remove_device") + r'''
int main(void) {
    struct packet_router apr={0}; struct device parent={.data=&apr};
    struct apr_device adev={.dev={.parent=&parent},.svc={.id=1}};
    apr.svcs_idr=&adev.svc;
    int ret=apr_remove_device(&adev.dev,NULL);
    fprintf(stderr,"unbound unregister: ret=%d unregistered=%u route_present=%d\n",
            ret,unregistered,apr.svcs_idr!=NULL);
    assert(!ret && !apr.svcs_idr && unregistered==1);
}
'''
        run_c(route)

    def test_gpi_pause_release(self):
        path = "drivers/dma/qcom/gpi.c"
        run_c(COMMON + GPI + function(path, "gpi_send_cmd") +
              function(path, "gpi_stop_chan") + function(path, "gpi_pause") +
              r'''
static int gpi_reset_chan(struct gchan *chan, enum gpi_cmd cmd) {
    return gpi_send_cmd(chan->gpii, chan, cmd);
}
static void vchan_synchronize(struct virt_dma_chan *vc) { tasklet_kill(&vc->task); }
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
        if (fail)
            fail_at = steps + 2;
        gpi_free_chan_resources(&g.gchan[0].chan);
        assert(!irq_depth && irq_enables == 1);
        assert(g.gchan[0].allocated == fail && g.gchan[0].ch_ring.configured == fail);
        if (fail)
            assert(g.pm_state == PREPARE_TERMINATE);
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
#define GPII_n_CH_k_CNTXT_0_CHSTATE 0xf
#define GPII_n_EV_k_CNTXT_0_CHSTATE 0xf
#define FIELD_GET(mask, value) ((value) & (mask))
#define CNTXT_0_CONFIG 0
#define CH_STATE_STOP_IN_PROC 4
#define CH_STATE_ERROR 15
#define CH_STATE_NOT_ALLOCATED 0
#define EV_STATE_NOT_ALLOCATED 0
static u32 gpi_read_reg(struct gpii *g, void *addr) { return *(u32 *)addr; }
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
            "gpi_send_cmd", "gpi_complete_cmd", "gpi_process_ch_ctrl_irq",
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
    assert(gpi_send_cmd(&g, NULL, GPI_EV_CMD_DEALLOC) == -EIO && g.ev_allocated);
    regs[0] = BIT(1);
    regs[2] = BIT(0);
    gpi_process_ch_ctrl_irq(&g);
    gpi_process_ev_ctrl_irq(&g);
    assert(!regs[0] && !regs[2] && !g.cmd_completion.done);

    deliver_match = true;
    ch_state = CH_STATE_ERROR;
    assert(gpi_send_cmd(&g, ch, GPI_CH_CMD_DE_ALLOC) == -EIO && ch->allocated);
    ch_state = 1;
    assert(!gpi_send_cmd(&g, ch, GPI_CH_CMD_DE_ALLOC) && !ch->allocated);
    assert(!gpi_send_cmd(&g, NULL, GPI_EV_CMD_DEALLOC) && !g.ev_allocated);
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

    def test_gpi_init_rollback(self):
        path = "drivers/dma/qcom/gpi.c"
        run_c(COMMON + GPI + function(path, "gpi_send_cmd") + r'''
static void vchan_synchronize(struct virt_dma_chan *vc) { tasklet_kill(&vc->task); }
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
              function(path, "gpi_unprepare") + function(path, "gpi_ch_init") +
              function(path, "gpi_alloc_chan_resources") + r'''
static void init(struct gpii *g, struct gpi_dev *dev) {
 memset(g, 0, sizeof(*g)); g->gpi_dev = dev; current = g;
 for (int i = 0; i < 2; i++) { g->gchan[i].gpii = g; g->gchan[i].chid = i; }
 steps = ring_allocs = fail_at = fail_cleanup_at = fail_ring = fail_irq = 0;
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
   assert(g.gchan[0].ch_ring.configured && !g.gchan[1].ch_ring.configured);
   assert(!g.ev_ring.configured && g.pm_state == DISABLE_STATE && !g.configured_irq);
   assert(g.gchan[0].pm_state == CONFIG_STATE && g.gchan[1].pm_state == DISABLE_STATE);
   if (fault >= 3) assert(count[GPI_CH_CMD_DE_ALLOC][0] == 1);
   if (fault >= 4) assert(count[GPI_CH_CMD_DE_ALLOC][1] == 1);
   if (fault == 5) {
     int dealloc1 = -1, dealloc0 = -1;
     for (int i = 0; i < steps; i++) if (trace_cmd[i] == GPI_CH_CMD_DE_ALLOC) {
       if (trace_ch[i] == 1) dealloc1 = i; else dealloc0 = i;
     }
     assert(dealloc1 >= 0 && dealloc1 < dealloc0);
   }
   fail_at = 0;
   assert(!gpi_alloc_chan_resources(&g.gchan[1].chan));
   assert(g.pm_state == ACTIVE_STATE); clean(&g);
 }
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
 init(&g, &dev); fail_at = 5; fail_cleanup_at = 7;
 assert(gpi_alloc_chan_resources(&g.gchan[1].chan) == -EIO);
 assert(g.pm_state == PREPARE_TERMINATE && g.gchan[1].ch_ring.configured);
 assert(g.ev_ring.configured && g.configured_irq);
 fail_at = fail_cleanup_at = 0;
 assert(!gpi_alloc_chan_resources(&g.gchan[1].chan)); clean(&g);
 /* Recover via peer release: failed rings must not masquerade as held resources. */
 init(&g, &dev); fail_at = 5; fail_cleanup_at = 7;
 assert(gpi_alloc_chan_resources(&g.gchan[1].chan) == -EIO);
 fail_at = fail_cleanup_at = 0;
 assert(!gpi_unprepare(&g));
 assert(g.gchan[0].ch_ring.configured && !g.gchan[1].ch_ring.configured);
 assert(g.gchan[0].pm_state == CONFIG_STATE && g.gchan[1].pm_state == DISABLE_STATE);
 g.gchan[0].resources_allocated = false;
 assert(!gpi_unprepare(&g));
 assert(!g.gchan[0].ch_ring.configured && !g.gchan[1].ch_ring.configured);
 assert(!gpi_alloc_chan_resources(&g.gchan[0].chan));
 assert(g.gchan[0].pm_state == CONFIG_STATE && !g.gchan[0].allocated);
 assert(!gpi_alloc_chan_resources(&g.gchan[1].chan));
 assert(g.pm_state == ACTIVE_STATE); clean(&g);
 dev.removing = true;
 assert(gpi_alloc_chan_resources(&g.gchan[0].chan) == -ENODEV);
 puts("GPI: 5 hardware faults, 2 allocation faults, IRQ/protocol faults, teardown timeout/retry PASS");
}
''')


    def test_qca_rx_power_cycle(self):
        path = "drivers/bluetooth/hci_qca.c"
        run_c(COMMON + QCA + function("drivers/bluetooth/hci_h4.c", "h4_recv_buf", False) +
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
        functions = function('drivers/bluetooth/hci_h4.c','h4_recv_buf',False)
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
        run_c(COMMON + GPI + function(path, "gpi_send_cmd") +
              function(path, "gpi_stop_chan") + function(path, "gpi_unprepare") + r'''
#include <pthread.h>
#include <semaphore.h>
static bool provider, dma_registered, hold_ref;
static sem_t waiting_ref, released_ref;
static int freed_configs, freed_channels;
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
static void vchan_free_chan_resources(struct virt_dma_chan *vc) {
 assert(!provider && !dma_registered && vc->task == 1);
 if (vc->resources) { freed_channels++; vc->resources = false; }
}
#define kfree(p) do { if (p) freed_configs++; } while (0)
''' + function(path, "gpi_free_chan_memory") + function(path, "gpi_release") + function(path, "gpi_remove") + r'''
static void setup(struct platform_device *pdev, struct gpi_dev *dev, struct gpii *instances) {
 memset(instances, 0, sizeof(*instances) * 3);
 dev->gpiis = instances; dev->max_gpii = 3; dev->gpii_mask = BIT(2);
 pdev->data = dev; dev->dev = &pdev->dev; dev->removing = false; dev->released.done = 0;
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
 steps = fail_at = fail_cleanup_at = freed_configs = freed_channels = irq_depth = irq_enables = 0;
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
 assert(instances[2].ev_task && freed_channels == 2);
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
