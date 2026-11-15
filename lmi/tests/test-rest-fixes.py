#!/usr/bin/env python3
"""Fault injection against the actual transport/DMA driver functions."""
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]


def function(path, name):
    source = (ROOT / path).read_text()
    start = re.search(r"^static [^;{}]*\b" + name + r"\(", source, re.M).start()
    opening = source.index("{", start)
    depth, end = 1, opening + 1
    while depth:
        depth += (source[end] == "{") - (source[end] == "}")
        end += 1
    return source[start:end]


def run_c(source, *, pthread=False):
    with tempfile.TemporaryDirectory(prefix="lmi-rest-") as tmp:
        src, exe = Path(tmp) / "test.c", Path(tmp) / "test"
        src.write_text(source)
        subprocess.run(["cc", "-std=gnu11", "-Wall", "-Werror",
                        "-Wno-unused-variable", "-Wno-sign-compare",
                        *(["-pthread"] if pthread else []),
                        str(src), "-o", str(exe)], check=True)
        subprocess.run([str(exe)], check=True)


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
#define USB_PDPHY_RX_BUFFER_REG 0x80
#define RX_FRAME_TYPE 7
#define TCPC_TX_SOP 0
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
static unsigned ack, reads, writes, delivered, fail_read;
static bool fail_write;
static int regmap_write(void *map, unsigned reg, unsigned value) {
    assert(reg == USB_PDPHY_RX_ACKNOWLEDGE_REG); writes++;
    if (fail_write) return -EIO;
    ack = value; return 0;
}
static int regmap_read(void *map, unsigned reg, unsigned *value) {
    reads++;
    if (reg == fail_read) return -EIO;
    *value = reg == USB_PDPHY_RX_SIZE_REG ? 1 : 0; return 0;
}
static int regmap_bulk_read(void *map, unsigned reg, u8 *data, unsigned size) {
    reads++;
    if (reg == fail_read) return -EIO;
    memset(data, 0, size); return 0;
}
static void tcpm_pd_receive(void *port, struct pd_message *msg, int type) { delivered++; }
'''


APR = r'''
#include <pthread.h>
#include <semaphore.h>
#include <stdatomic.h>
#include <stddef.h>
#include <stdlib.h>
typedef uint16_t __unused_u16;
#define container_of(p,t,m) ((t *)((char *)(p) - offsetof(t,m)))
struct srcu_struct { pthread_rwlock_t rw; };
static int srcu_read_lock(struct srcu_struct *s) { pthread_rwlock_rdlock(&s->rw); return 0; }
static void srcu_read_unlock(struct srcu_struct *s, int idx) { pthread_rwlock_unlock(&s->rw); }
static sem_t looked_up, resume_rx, removed_from_idr, synchronizing;
static _Thread_local bool pause_rx;
static atomic_bool removed;
static void synchronize_srcu(struct srcu_struct *s) {
    sem_post(&synchronizing);
    pthread_rwlock_wrlock(&s->rw); pthread_rwlock_unlock(&s->rw);
}
static void unlock(pthread_mutex_t *m) {
    pthread_mutex_unlock(m);
    if (pause_rx) { pause_rx = false; sem_post(&looked_up); sem_wait(&resume_rx); }
}
#define spin_lock_irqsave(m, flags) pthread_mutex_lock(m)
#define spin_unlock_irqrestore(m, flags) unlock(m)
#define spin_lock(m) pthread_mutex_lock(m)
#define spin_unlock(m) pthread_mutex_unlock(m)
struct apr_device;
struct apr_resp_pkt;
struct apr_driver { int (*callback)(struct apr_device *, const struct apr_resp_pkt *); void (*remove)(struct apr_device *); };
struct device { struct apr_driver *driver; struct device *parent; void *data; };
struct pkt_router_svc { struct device *dev; int id; struct packet_router *pr; };
struct apr_device { struct device dev; struct pkt_router_svc svc; const char *service_path; };
struct packet_router { struct device *dev; struct srcu_struct svcs_srcu;
    pthread_mutex_t svcs_lock; struct pkt_router_svc *svcs_idr; };
#define to_apr_device(p) container_of(p, struct apr_device, dev)
#define svc_to_apr_device(p) container_of(p, struct apr_device, svc)
#define to_apr_driver(p) (p)
#define dev_get_drvdata(p) ((p)->data)
static struct pkt_router_svc *idr_find(struct pkt_router_svc **idr, int id) { return *idr; }
static void idr_remove(struct pkt_router_svc **idr, int id) {
    *idr = NULL; sem_post(&removed_from_idr);
}
struct apr_hdr { uint16_t hdr_field, pkt_size; uint8_t src_svc, src_domain;
    uint16_t src_port; uint8_t dest_svc, dest_domain; uint16_t dest_port;
    uint32_t token, opcode; } __attribute__((packed));
struct apr_resp_pkt { struct apr_hdr hdr; void *payload; int payload_size; };
struct apr_rx_buf { int len; unsigned char buf[20]; };
#define APR_HDR_SIZE sizeof(struct apr_hdr)
#define APR_HDR_FIELD_VER(h) ((h) & 15)
#define APR_HDR_FIELD_SIZE_BYTES(h) (((h) & 0xf0) >> 2)
#define APR_HDR_FIELD_MT(h) (((h) >> 8) & 3)
#define APR_PKT_VER 0
#define APR_MSG_TYPE_MAX 4
#define APR_DOMAIN_MAX 8
#define APR_SVC_MAX 32
static int callbacks;
static int callback(struct apr_device *adev, const struct apr_resp_pkt *resp) {
    assert(!atomic_load(&removed)); callbacks++; return 0;
}
static void remove_consumer(struct apr_device *adev) { atomic_store(&removed, true); }
static struct packet_router apr;
static struct apr_device adev;
static struct apr_rx_buf packet = { .len = 20 };
'''


class RestFixes(unittest.TestCase):

    def test_apr_callback_remove_barrier(self):
        path = "drivers/soc/qcom/apr.c"
        run_c(COMMON + APR + function(path, "apr_do_rx_callback") +
              function(path, "pkt_router_remove_svc") + function(path, "apr_device_remove") + r'''
static unsigned unregistered;
static void device_unregister(struct device *dev) {
    assert(!apr.svcs_idr);
    if (dev->driver) apr_device_remove(dev);
    unregistered++;
}
''' + function(path, "apr_remove_device") + r'''
static void *receive(void *arg) {
    pause_rx = true;
    assert(!apr_do_rx_callback(&apr, &packet)); return NULL;
}
static void *remove_service(void *arg) { apr_device_remove(&adev.dev); return NULL; }
int main(void) {
    struct apr_driver drv = { callback, remove_consumer };
    struct device parent = { .data = &apr };
    adev.dev.driver = &drv; adev.dev.parent = &parent; adev.svc.dev = &parent; adev.svc.pr = &apr;
    apr.dev = &parent; apr.svcs_idr = &adev.svc;
    pthread_mutex_init(&apr.svcs_lock, NULL);
    pthread_rwlock_init(&apr.svcs_srcu.rw, NULL);
    sem_init(&looked_up, 0, 0); sem_init(&resume_rx, 0, 0);
    sem_init(&removed_from_idr, 0, 0); sem_init(&synchronizing, 0, 0);
    struct apr_hdr *hdr = (void *)packet.buf;
    hdr->hdr_field = 0x50; hdr->pkt_size = 20;
    pthread_t rx, rm;
    pthread_create(&rx, NULL, receive, NULL); sem_wait(&looked_up);
    pthread_create(&rm, NULL, remove_service, NULL);
    sem_wait(&removed_from_idr); sem_wait(&synchronizing);
    assert(!atomic_load(&removed));
    assert(apr_do_rx_callback(&apr, &packet) == -EINVAL);
    sem_post(&resume_rx);
    pthread_join(rx, NULL); pthread_join(rm, NULL);
    assert(atomic_load(&removed) && callbacks == 1);
    assert(apr_do_rx_callback(&apr, &packet) == -EINVAL);
    adev.dev.driver = NULL; apr.svcs_idr = &adev.svc;
    assert(!apr_remove_device(&adev.dev, NULL) && !apr.svcs_idr && unregistered == 1);
    puts("APR: remove blocks behind in-flight callback; new callbacks excluded; unbound service withdrawn PASS");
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
