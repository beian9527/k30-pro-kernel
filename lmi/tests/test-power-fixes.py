#!/usr/bin/env python3
"""Exercise actual power driver functions with register and supplier faults.

This is an offline regression harness, not a substitute for PMIC hardware tests.
No copied implementations of the functions under test are used.
"""

from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
SMB = ROOT / "drivers/power/supply/qcom_smbx.c"


def function(source, name):
    start = re.search(r"^static [^\n]*\b" + name + r"\(", source, re.M).start()
    opening = source.index("{", start)
    depth = 1
    end = opening + 1
    while depth:
        depth += (source[end] == "{") - (source[end] == "}")
        end += 1
    return source[start:end]


def declaration(source, prefix):
    start = source.index(prefix)
    return source[start:source.index("\n};", start) + 3]


STUBS = r'''
#include <assert.h>
#include <errno.h>
#include <limits.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
typedef uint8_t u8;
typedef uint16_t u16;
typedef uint32_t u32;
typedef int irqreturn_t;
#define IRQ_HANDLED 1
#define BIT(n) (1U << (n))
#define GENMASK(h, l) ((~0U >> (31 - (h))) & (~0U << (l)))
#define ARRAY_SIZE(a) (sizeof(a) / sizeof((a)[0]))
#define min(a, b) ((a) < (b) ? (a) : (b))
#define min_t(t, a, b) min((t)(a), (t)(b))
#define round_down(v, s) ((v) - (v) % (s))
#define READ_ONCE(x) (x)
#define WRITE_ONCE(x, v) ((x) = (v))
#define container_of(p, t, m) ((t *)((char *)(p) - offsetof(t, m)))
#define msecs_to_jiffies(v) (v)
static int errors, warnings;
static void dev_err(void *dev, const char *fmt, ...) { errors++; }
static void dev_warn(void *dev, const char *fmt, ...) { warnings++; }
static void dev_dbg(void *dev, const char *fmt, ...) { }
static void dev_info(void *dev, const char *fmt, ...) { }
static int dev_err_probe(void *dev, int rc, const char *fmt, ...) { return rc; }
#define dev_err_ratelimited dev_err
struct device { bool board, supplier; u32 board_ua; int property_error; };
struct mutex { bool held; };
static void mutex_lock(struct mutex *m) { assert(!m->held); m->held = true; }
static void mutex_unlock(struct mutex *m) { assert(m->held); m->held = false; }
#define lockdep_assert_held(m) assert((m)->held)
struct work_struct { int unused; };
struct delayed_work { struct work_struct work; bool disabled; };
static unsigned int queued, last_delay;
static void *system_percpu_wq;
static bool schedule_delayed_work(struct delayed_work *w, unsigned int delay)
{
    if (w->disabled) return false;
    queued++; last_delay = delay; return true;
}
static bool mod_delayed_work(void *q, struct delayed_work *w, unsigned int delay)
{ return schedule_delayed_work(w, delay); }
static void disable_delayed_work_sync(struct delayed_work *w) { w->disabled = true; }
struct regmap {
    unsigned int regs[0x1000], reads[0x1000], writes[0x1000];
    int read_fault, write_fault;
};
static int regmap_read(struct regmap *m, unsigned int addr, unsigned int *val)
{
    assert(addr < ARRAY_SIZE(m->regs)); m->reads[addr]++;
    if ((int)addr == m->read_fault) return -EIO;
    *val = m->regs[addr]; return 0;
}
static int regmap_write(struct regmap *m, unsigned int addr, unsigned int val)
{
    assert(addr < ARRAY_SIZE(m->regs)); m->writes[addr]++;
    if ((int)addr == m->write_fault) return -EIO;
    m->regs[addr] = val; return 0;
}
static int regmap_update_bits(struct regmap *m, unsigned int addr,
                              unsigned int mask, unsigned int val)
{
    unsigned int old;
    int rc = regmap_read(m, addr, &old);
    return rc ? rc : regmap_write(m, addr, (old & ~mask) | (val & mask));
}
#define regmap_write_bits regmap_update_bits
static int regmap_bulk_read(struct regmap *m, unsigned int addr, u8 *buf, size_t n)
{
    for (size_t i = 0; i < n; i++) {
        unsigned int val;
        int rc = regmap_read(m, addr + i, &val);
        if (rc) return rc;
        buf[i] = val;
    }
    return 0;
}
static unsigned int get_unaligned_be16(const u8 *p) { return p[0] * 256U + p[1]; }
static bool device_property_present(struct device *d, const char *key)
{ return !strcmp(key, "power-supplies") ? d->supplier : d->board; }
static int device_property_read_u32(struct device *d, const char *key, u32 *val)
{ *val = d->board_ua; return d->property_error; }
enum power_supply_property {
    POWER_SUPPLY_PROP_ONLINE, POWER_SUPPLY_PROP_CURRENT_NOW,
    POWER_SUPPLY_PROP_USB_TYPE, POWER_SUPPLY_PROP_STATUS,
    POWER_SUPPLY_PROP_TECHNOLOGY, POWER_SUPPLY_PROP_CAPACITY,
    POWER_SUPPLY_PROP_VOLTAGE_NOW, POWER_SUPPLY_PROP_PRESENT, POWER_SUPPLY_PROP_TEMP,
};
enum {
    POWER_SUPPLY_USB_TYPE_UNKNOWN, POWER_SUPPLY_USB_TYPE_C,
    POWER_SUPPLY_USB_TYPE_PD, POWER_SUPPLY_USB_TYPE_PD_PPS,
    POWER_SUPPLY_USB_TYPE_SDP, POWER_SUPPLY_USB_TYPE_CDP, POWER_SUPPLY_USB_TYPE_DCP,
    POWER_SUPPLY_STATUS_UNKNOWN, POWER_SUPPLY_STATUS_FULL,
    POWER_SUPPLY_STATUS_DISCHARGING, POWER_SUPPLY_STATUS_CHARGING,
    POWER_SUPPLY_STATUS_NOT_CHARGING, POWER_SUPPLY_TECHNOLOGY_LION,
    POWER_SUPPLY_HEALTH_OVERVOLTAGE, POWER_SUPPLY_HEALTH_COLD,
    POWER_SUPPLY_HEALTH_OVERHEAT, POWER_SUPPLY_HEALTH_COOL,
    POWER_SUPPLY_HEALTH_WARM, POWER_SUPPLY_HEALTH_GOOD,
    POWER_SUPPLY_CHARGE_BEHAVIOUR_AUTO, POWER_SUPPLY_CHARGE_BEHAVIOUR_INHIBIT_CHARGE,
};
union power_supply_propval { int intval; const char *strval; };
struct power_supply { void *drv_data; };
static int source_online, source_ua, source_type, source_error, notifications;
static int power_supply_get_property_from_supplier(struct power_supply *psy,
                  enum power_supply_property prop, union power_supply_propval *val)
{
    if (source_error) return source_error;
    switch (prop) {
    case POWER_SUPPLY_PROP_ONLINE: val->intval = source_online; break;
    case POWER_SUPPLY_PROP_CURRENT_NOW: val->intval = source_ua; break;
    case POWER_SUPPLY_PROP_USB_TYPE: val->intval = source_type; break;
    default: return -EINVAL;
    }
    return 0;
}
static void power_supply_changed(struct power_supply *psy) { notifications++; }
static void *power_supply_get_drvdata(struct power_supply *psy) { return psy->drv_data; }
static int charger_status, charger_error;
static int power_supply_get_property(struct power_supply *p,
                  enum power_supply_property prop, union power_supply_propval *val)
{ val->intval = charger_status; return charger_error; }
struct qcom_fg_chip { struct device *dev; struct power_supply *chg_psy; };
static int fg_soc, fg_ua, fg_current_error, fg_capacity_error;
static int qcom_fg_get_capacity(struct qcom_fg_chip *c, int *val)
{ *val = fg_soc; return fg_capacity_error; }
static int qcom_fg_get_current(struct qcom_fg_chip *c, int *val)
{ *val = fg_ua; return fg_current_error; }
static int qcom_fg_get_voltage(struct qcom_fg_chip *c, int *val) { return -EIO; }
static int qcom_fg_get_temperature(struct qcom_fg_chip *c, int *val) { return -EIO; }
struct pm8xxx_rtc { struct device *dev; void *nvmem_cell; bool use_uefi, has_offset; u32 offset; };
static u32 raw_seconds, stored_offset;
static int backend_writes, backend_error;
static int pm8xxx_rtc_read_raw(struct pm8xxx_rtc *r, u32 *v) { *v = raw_seconds; return 0; }
static int pm8xxx_rtc_write_nvmem_offset(struct pm8xxx_rtc *r, u32 v)
{ backend_writes++; stored_offset = v; return backend_error; }
static int pm8xxx_rtc_write_uefi_offset(struct pm8xxx_rtc *r, u32 v)
{ backend_writes++; stored_offset = v; return backend_error; }
'''


CASES = r'''
static struct regmap map;
static struct device dev;
static struct power_supply psy;
static struct smb_chip chip;
static void reset(const struct smb_variant *v)
{
    memset(&map, 0, sizeof(map)); memset(&dev, 0, sizeof(dev));
    memset(&chip, 0, sizeof(chip)); map.read_fault = map.write_fault = -1;
    chip.dev = &dev; chip.regmap = &map; chip.variant = v; chip.gen = v->gen;
    chip.icl_step_ua = v->icl_step_ua; chip.icl_max_ua = v->icl_max_ua;
    chip.ready = true; chip.chg_psy = &psy; psy.drv_data = &chip;
    map.regs[USBIN_INT_RT_STS] = USBIN_PLUGIN_RT_STS_BIT;
    map.regs[APSD_STATUS] = APSD_DTC_STATUS_DONE_BIT;
    map.regs[APSD_RESULT_STATUS] = CDP_CHARGER_BIT;
    map.regs[FLOAT_VOLTAGE_CFG] = 80;
    map.regs[JEITA_EN_CFG] = JEITA_EN_HARDLIMIT_BIT;
    map.regs[SMB5_JEITA_HARD_THRESHOLD_CFG] = 0x10;
    map.regs[SMB5_JEITA_HARD_THRESHOLD_CFG + 2] = 0x60;
    source_online = 1; source_ua = 3000000; source_type = POWER_SUPPLY_USB_TYPE_C;
    source_error = 0; queued = last_delay = errors = warnings = notifications = 0;
}
static void work(void) { smb_status_change_work(&chip.status_change_work.work); }
static int limit(void)
{
    int v;
    assert(smb_get_configured_current_limit(&chip, &v) == 0); return v;
}
static void fcc_cases(void)
{
    const struct smb_variant *variants[] = {
        &pmi8998_variant, &pm660_variant, &pm8150b_variant, &pm7250b_variant,
    };
    for (size_t i = 0; i < ARRAY_SIZE(variants); i++) {
        const struct smb_variant *v = variants[i];
        reset(v); map.regs[FAST_CHARGE_CURRENT_CFG] = 120;
        assert(smb_set_fast_charge_current(&chip, -EINVAL) == 0);
        assert(map.regs[FAST_CHARGE_CURRENT_CFG] * v->fcc_step_ua == v->fcc_default_ua);
        dev.board = true; dev.board_ua = 3000000;
        assert(smb_set_fast_charge_current(&chip, -EINVAL) == 0);
        assert(map.regs[FAST_CHARGE_CURRENT_CFG] * v->fcc_step_ua == v->fcc_default_ua);
        assert(smb_set_fast_charge_current(&chip, 3000000) == 0);
        assert(map.regs[FAST_CHARGE_CURRENT_CFG] * v->fcc_step_ua == 3000000);
        for (unsigned int ua = 0; ua < 9000000; ua += 12347) {
            unsigned int old = map.regs[FAST_CHARGE_CURRENT_CFG];
            dev.board_ua = ua;
            int rc = smb_set_fast_charge_current(&chip, 3500000);
            if (rc) { assert(rc == -EINVAL); assert(map.regs[FAST_CHARGE_CURRENT_CFG] == old); }
            else {
                unsigned int actual = map.regs[FAST_CHARGE_CURRENT_CFG] * v->fcc_step_ua;
                assert(actual <= ua && actual <= 3500000 && actual <= v->fcc_max_ua);
            }
        }
        dev.board_ua = UINT_MAX;
        assert(smb_set_fast_charge_current(&chip, INT_MAX) == 0);
        assert(map.regs[FAST_CHARGE_CURRENT_CFG] * v->fcc_step_ua == v->fcc_max_ua);
    }
    reset(&pm8150b_variant); dev.board = true; dev.board_ua = 25000;
    assert(smb_set_fast_charge_current(&chip, 3000000) == -EINVAL);
    dev.board_ua = 1950000;
    assert(smb_set_fast_charge_current(&chip, 25000) == -EINVAL);
    assert(smb_set_fast_charge_current(&chip, 0) == -EINVAL);
    dev.property_error = -EIO;
    assert(smb_set_fast_charge_current(&chip, 3000000) == -EIO);
    dev.property_error = 0; map.write_fault = FAST_CHARGE_CURRENT_CFG;
    assert(smb_set_fast_charge_current(&chip, 3000000) == -EIO);
}
static void float_voltage_cases(void)
{
    /* Hardware selector endpoints from the 7.3.4 stable SMB2 fix. */
    reset(&pmi8998_variant);
    assert(smb_set_float_voltage(&chip, 3487500) == 0);
    assert(map.regs[FLOAT_VOLTAGE_CFG] == 0);
    assert(smb_check_charge_config(&chip) == 0);
    assert(smb_set_float_voltage(&chip, 4920000) == 0);
    assert(map.regs[FLOAT_VOLTAGE_CFG] == 191);
    assert(smb_check_charge_config(&chip) == 0);
    map.regs[FLOAT_VOLTAGE_CFG] = 192;
    assert(smb_check_charge_config(&chip) == -EINVAL);
    reset(&pm8150b_variant);
    assert(smb_set_float_voltage(&chip, 3600000) == 0);
    assert(map.regs[FLOAT_VOLTAGE_CFG] == 0);
    assert(smb_set_float_voltage(&chip, 4790000) == 0);
    assert(map.regs[FLOAT_VOLTAGE_CFG] == 119);
    assert(smb_set_float_voltage(&chip, 4790001) == -EINVAL);
    assert(map.regs[FLOAT_VOLTAGE_CFG] == 119);
    map.write_fault = FLOAT_VOLTAGE_CFG;
    assert(smb_set_float_voltage(&chip, 4200000) == -EIO);
}
static void protection_cases(void)
{
    const struct smb_variant *variants[] = { &pmi8998_variant, &pm8150b_variant };
    for (size_t i = 0; i < ARRAY_SIZE(variants); i++) {
        reset(variants[i]); map.regs[WD_CFG] = SMB_WATCHDOG_ENABLE_MASK;
        assert(smb_init_hw(&chip, chip.variant->init_seq, chip.variant->init_seq_len) == 0);
        assert(!(map.regs[WD_CFG] & SMB_WATCHDOG_ENABLE_MASK));
        assert(!map.regs[CHARGING_ENABLE_CMD]);
        assert(smb_check_charge_config(&chip) == 0);
        map.regs[WD_CFG] = WDOG_TIMER_EN_BIT;
        assert(smb_check_charge_config(&chip) == -EINVAL);
        map.regs[WD_CFG] = 0;
        unsigned int registers[] = { WD_CFG, FLOAT_VOLTAGE_CFG, JEITA_EN_CFG };
        for (size_t j = 0; j < ARRAY_SIZE(registers); j++) {
            map.read_fault = registers[j]; assert(smb_check_charge_config(&chip) == -EIO);
        }
    }
    reset(&pmi8998_variant); map.regs[JEITA_EN_CFG] = 0x0f;
    assert(smb_check_charge_config(&chip) == -EINVAL);
    reset(&pm8150b_variant); map.regs[JEITA_EN_CFG] = 0;
    assert(smb_check_charge_config(&chip) == 0); /* Soft JEITA is not the hard limit. */
    map.regs[SMB5_JEITA_HARD_THRESHOLD_CFG] = 0x70;
    assert(smb_check_charge_config(&chip) == -EINVAL);
    map.regs[SMB5_JEITA_HARD_THRESHOLD_CFG] = 0;
    assert(smb_check_charge_config(&chip) == -EINVAL);
    map.read_fault = SMB5_JEITA_HARD_THRESHOLD_CFG;
    assert(smb_check_charge_config(&chip) == -EIO);
    reset(&pm8150b_variant); map.regs[FLOAT_VOLTAGE_CFG] = 120;
    assert(smb_check_charge_config(&chip) == -EINVAL);
}
static void budget_cases(void)
{
    int ua;
    reset(&pm8150b_variant); dev.supplier = true;
    assert(smb_get_current_max(&chip, &ua) == 0 && ua == 3000000);
    work(); assert(limit() == 3000000);
    assert(smb_set_user_current_limit(&chip, 1000000) == 0 && limit() == 1000000);
    source_ua = 1500000; work(); assert(limit() == 1000000);
    assert(smb_get_current_max(&chip, &ua) == 0 && ua == 1500000);
    assert(smb_set_user_current_limit(&chip, chip.icl_max_ua) == 0);
    work(); assert(limit() == 1500000);
    source_type = POWER_SUPPLY_USB_TYPE_PD; source_ua = 500000;
    work(); assert(limit() == 500000); /* BC1.2 cannot override PD. */
    source_type = POWER_SUPPLY_USB_TYPE_PD_PPS; source_ua = 25000;
    work(); assert(limit() == 0); /* A sub-step standby budget suspends USBIN. */
    source_ua = 3000000; source_online = 0; work(); assert(limit() == 0);
    source_online = 1; source_type = POWER_SUPPLY_USB_TYPE_C;
    work(); assert(limit() == 3000000); /* Resume even when power-path ONLINE was zero. */
    source_ua = 500000; work(); assert(limit() == 1500000); /* Default Rp plus CDP. */
    source_ua = 9000000; work(); assert(limit() == (int)chip.icl_max_ua);
    source_ua = 0; work(); assert(limit() == 0);
    source_ua = -1; assert(smb_get_current_max(&chip, &ua) == -EINVAL);
    source_error = -ENODEV; work(); assert(limit() == 0);
    source_error = 0; source_ua = 3000000;
    map.regs[USBIN_INT_RT_STS] = 0; chip.apsd_retries = 3;
    work(); assert(limit() == 0 && chip.apsd_retries == 0);
    map.regs[USBIN_INT_RT_STS] = USBIN_PLUGIN_RT_STS_BIT;
    work(); assert(limit() == 3000000);
    smb_external_power_changed(&psy); assert(last_delay == 0);
    chip.ready = false;
    assert(smb_set_user_current_limit(&chip, 1000000) == -EAGAIN);
    assert(smb_set_charge_behaviour(&chip, POWER_SUPPLY_CHARGE_BEHAVIOUR_AUTO) == -EAGAIN);
    assert(!map.regs[CHARGING_ENABLE_CMD]);
    smb_disable_status_change_work(&chip); queued = 0;
    smb_external_power_changed(&psy); assert(queued == 0);
}
static void apsd_cases(void)
{
    reset(&pm8150b_variant); map.regs[APSD_STATUS] = 0;
    for (unsigned int i = 0; i < SMB_APSD_MAX_RETRIES; i++) {
        work(); assert(last_delay == (1000U << i)); assert(limit() == 500000);
    }
    for (int i = 0; i < 8; i++) work();
    assert(queued == SMB_APSD_MAX_RETRIES);
    assert(map.writes[CMD_APSD] == SMB_APSD_MAX_RETRIES && warnings == 1);
    smb_handle_usb_plugin(0, &chip); assert(chip.apsd_retries == 0);
    map.write_fault = CMD_APSD; queued = 0; work();
    assert(errors == 1 && queued == 0);
    work(); assert(queued == 0);
    map.write_fault = -1; map.regs[APSD_STATUS] = APSD_DTC_STATUS_DONE_BIT;
    work(); assert(chip.apsd_retries == 0 && limit() == 1500000);
}
static void health_cases(void)
{
    int val;
    reset(&pm8150b_variant);
    assert(smb5_get_prop_health(&chip, &val) == 0 && val == POWER_SUPPLY_HEALTH_GOOD);
    assert(map.reads[BATTERY_CHARGER_STATUS_7] == 1);
    map.regs[BATTERY_CHARGER_STATUS_7] = SMB5_CHARGER_ERROR_STATUS_BAT_OV_BIT;
    for (int i = 0; i < 5; i++) {
        assert(smb5_get_prop_health(&chip, &val) == 0 && val == POWER_SUPPLY_HEALTH_OVERVOLTAGE);
    }
    assert(map.reads[BATTERY_CHARGER_STATUS_7] == 6 && errors == 0);
    map.read_fault = BATTERY_CHARGER_STATUS_7;
    assert(smb5_get_prop_health(&chip, &val) == -EIO);
    map.write_fault = CHARGING_ENABLE_CMD; errors = 0;
    smb_disable_charging(&chip); assert(errors == 1);
}
static void fg_cases(void)
{
    struct qcom_fg_chip fg = {0}; struct power_supply battery = { .drv_data = &fg };
    union power_supply_propval val;
    fg_soc = 100; fg_ua = -100000;
    assert(!qcom_fg_get_property(&battery, POWER_SUPPLY_PROP_STATUS, &val));
    assert(val.intval == POWER_SUPPLY_STATUS_DISCHARGING);
    fg_capacity_error = -EIO;
    assert(!qcom_fg_get_property(&battery, POWER_SUPPLY_PROP_STATUS, &val));
    fg_capacity_error = 0; fg_soc = 99;
    assert(!qcom_fg_get_property(&battery, POWER_SUPPLY_PROP_STATUS, &val));
    assert(val.intval == POWER_SUPPLY_STATUS_DISCHARGING);
    fg_soc = 100; fg_ua = 100000;
    assert(!qcom_fg_get_property(&battery, POWER_SUPPLY_PROP_STATUS, &val));
    assert(val.intval == POWER_SUPPLY_STATUS_CHARGING);
    fg_ua = 0;
    assert(!qcom_fg_get_property(&battery, POWER_SUPPLY_PROP_STATUS, &val));
    assert(val.intval == POWER_SUPPLY_STATUS_FULL);
    fg_soc = 99;
    assert(!qcom_fg_get_property(&battery, POWER_SUPPLY_PROP_STATUS, &val));
    assert(val.intval == POWER_SUPPLY_STATUS_NOT_CHARGING);
    fg.chg_psy = &psy; charger_status = POWER_SUPPLY_STATUS_FULL; fg_ua = -100000;
    assert(!qcom_fg_get_property(&battery, POWER_SUPPLY_PROP_STATUS, &val));
    assert(val.intval == POWER_SUPPLY_STATUS_FULL);
    charger_status = POWER_SUPPLY_STATUS_UNKNOWN;
    assert(!qcom_fg_get_property(&battery, POWER_SUPPLY_PROP_STATUS, &val));
    assert(val.intval == POWER_SUPPLY_STATUS_DISCHARGING);
    fg_current_error = -EIO;
    assert(qcom_fg_get_property(&battery, POWER_SUPPLY_PROP_STATUS, &val) == -EIO);
}
static void rtc_cases(void)
{
    struct pm8xxx_rtc rtc = { .nvmem_cell = &map };
    raw_seconds = 1700000000; backend_writes = backend_error = 0;
    assert(!pm8xxx_rtc_update_offset(&rtc, raw_seconds));
    assert(backend_writes == 1 && stored_offset == 0);
    rtc.has_offset = true;
    assert(!pm8xxx_rtc_update_offset(&rtc, raw_seconds) && backend_writes == 1);
    rtc.nvmem_cell = NULL; rtc.use_uefi = true; rtc.has_offset = false;
    assert(!pm8xxx_rtc_update_offset(&rtc, raw_seconds) && backend_writes == 2);
    backend_error = -EIO;
    assert(pm8xxx_rtc_update_offset(&rtc, raw_seconds + 1) == -EIO);
    assert(rtc.offset == 0 && !rtc.has_offset);
    rtc.use_uefi = false;
    assert(pm8xxx_rtc_update_offset(&rtc, raw_seconds) == -ENODEV);
}
int main(int argc, char **argv)
{
    assert(argc == 2);
    if (!strcmp(argv[1], "fcc")) fcc_cases();
    else if (!strcmp(argv[1], "float-voltage")) float_voltage_cases();
    else if (!strcmp(argv[1], "protection")) protection_cases();
    else if (!strcmp(argv[1], "budget")) budget_cases();
    else if (!strcmp(argv[1], "apsd")) apsd_cases();
    else if (!strcmp(argv[1], "health")) health_cases();
    else if (!strcmp(argv[1], "fg")) fg_cases();
    else if (!strcmp(argv[1], "rtc")) rtc_cases();
    else return 2;
    return 0;
}
'''


class PowerFixes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if shutil.which("cc") is None:
            raise unittest.SkipTest("host C compiler is required")
        cls.workspace = tempfile.TemporaryDirectory(prefix="lmi-power-test-")
        cls.addClassCleanup(cls.workspace.cleanup)
        source = SMB.read_text()
        pieces = [STUBS, declaration(source, "enum smb_generation {")]
        pieces.append(source[source.index("#define SMB_STATUS_BLOCK_OFFSET"):
                             source.index("enum charger_status {")])
        for item in ("struct smb_init_register {", "struct smb_chip {",
                     "struct smb_variant {"):
            pieces.append(declaration(source, item))
        for name in (
            "smb_get_prop_usb_online", "smb_get_usb_present", "smb_apsd_get_charger_type",
            "smb_usb_type_current_ua", "smb_get_current_max", "smb_get_configured_current_limit",
            "smb_run_aicl", "smb_set_current_limit", "smb_set_user_current_limit",
            "smb_disable_status_change_work", "smb_status_change_work", "smb5_get_prop_health",
            "smb_set_charge_behaviour", "smb_handle_usb_plugin", "smb_external_power_changed",
        ):
            pieces.append(function(source, name))
        for name in ("smb2_init_seq", "smb5_init_seq"):
            pieces.append(declaration(source, "static const struct smb_init_register " + name))
        for name in ("pmi8998", "pm660", "pm8150b", "pm7250b"):
            pieces.append(declaration(source, "static const struct smb_variant " + name))
        for name in ("smb_init_hw", "smb_set_float_voltage", "smb_set_fast_charge_current", "smb_check_charge_config",
                     "smb_disable_charging"):
            pieces.append(function(source, name))
        pieces.append(function((ROOT / "drivers/power/supply/qcom_fg.c").read_text(),
                               "qcom_fg_get_property"))
        pieces.append(function((ROOT / "drivers/rtc/rtc-pm8xxx.c").read_text(),
                               "pm8xxx_rtc_update_offset"))
        pieces.append(CASES)
        harness = Path(cls.workspace.name) / "power.c"
        harness.write_text("\n\n".join(pieces))
        cls.binary = harness.with_suffix("")
        subprocess.run(["cc", "-std=gnu11", "-Wall", "-Wextra", "-Werror",
                        "-Wno-unused-parameter", "-Wno-sign-compare",
                        str(harness), "-o", str(cls.binary)], check=True)

    def run_case(self, case):
        subprocess.run([str(self.binary), case], check=True)

    def test_fcc_bounds_and_missing_metadata(self):
        self.run_case("fcc")

    def test_float_voltage_selectors_and_bounds(self):
        self.run_case("float-voltage")

    def test_required_protection_and_read_failures(self):
        self.run_case("protection")

    def test_tcpm_budget_reductions_standby_detach_and_user_cap(self):
        self.run_case("budget")

    def test_bounded_apsd_retries_and_write_failure(self):
        self.run_case("apsd")

    def test_health_snapshot_and_disable_error(self):
        self.run_case("health")

    def test_fg_discharge_at_full_soc(self):
        self.run_case("fg")

    def test_first_zero_rtc_offset_both_backends(self):
        self.run_case("rtc")

    def test_probe_safety_order(self):
        probe = function(SMB.read_text(), "smb_probe")
        disable = probe.index("CHARGING_ENABLE_CMD_BIT, 0")
        limits = probe.index("smb_set_fast_charge_current")
        protection = probe.index("smb_check_charge_config")
        enable = probe.index("CHARGING_ENABLE_CMD_BIT, CHARGING_ENABLE_CMD_BIT")
        ready = probe.index("WRITE_ONCE(chip->ready, true)")
        self.assertLess(disable, probe.index("devm_iio_channel_get"))
        self.assertLess(disable, probe.index("devm_power_supply_register"))
        self.assertLess(limits, protection)
        self.assertLess(protection, enable)
        self.assertLess(enable, ready)


if __name__ == "__main__":
    unittest.main(verbosity=2)
