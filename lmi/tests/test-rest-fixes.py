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


class RestFixes(unittest.TestCase):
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
