#!/usr/bin/env python3
"""Exercise actual power driver functions with register and supplier faults.

This is an offline regression harness, not a substitute for PMIC hardware tests.
No copied implementations of the functions under test are used.
"""

from pathlib import Path
import re
import shutil
import subprocess
import importlib
import tempfile
import unittest


fixture = importlib.import_module("test-rest-fixes")
run_command = fixture.run_command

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


def macro(source, name):
    lines = iter(source.splitlines(keepends=True))
    for line in lines:
        if line.startswith("#define " + name + "("):
            result = line
            while line.rstrip().endswith("\\"):
                line = next(lines)
                result += line
            return result
    raise ValueError(name)


STUBS = r'''
#include <assert.h>
#include <errno.h>
#include <limits.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdarg.h>
#include <stdio.h>
#include <string.h>
typedef uint8_t u8;
typedef uint16_t u16;
typedef uint32_t u32;
typedef int32_t s32;
typedef int irqreturn_t;
#define IRQ_HANDLED 1
#define BIT(n) (1U << (n))
#define GENMASK(h, l) ((~0U >> (31 - (h))) & (~0U << (l)))
#define ARRAY_SIZE(a) (sizeof(a) / sizeof((a)[0]))
#define min(a, b) ((a) < (b) ? (a) : (b))
#define min_t(t, a, b) min((t)(a), (t)(b))
#define READ_ONCE(x) (x)
#define WRITE_ONCE(x, v) ((x) = (v))
#define smp_load_acquire(p) __atomic_load_n(p, __ATOMIC_ACQUIRE)
#define smp_store_release(p, v) __atomic_store_n(p, v, __ATOMIC_RELEASE)
#define EPROBE_DEFER 517
#define container_of(p, t, m) ((t *)((char *)(p) - offsetof(t, m)))
#define msecs_to_jiffies(v) (v)
static int errors, warnings, infos;
static char last_error[256], last_info[256];
static void dev_err(void *dev, const char *fmt, ...)
{
    va_list ap; va_start(ap, fmt);
    vsnprintf(last_error, sizeof(last_error), fmt, ap); va_end(ap); errors++;
}
static void dev_warn(void *dev, const char *fmt, ...) { warnings++; }
static void dev_dbg(void *dev, const char *fmt, ...) { }
static void dev_info(void *dev, const char *fmt, ...)
{
    va_list ap; va_start(ap, fmt);
    vsnprintf(last_info, sizeof(last_info), fmt, ap); va_end(ap); infos++;
}
static int dev_err_probe(void *dev, int rc, const char *fmt, ...) { return rc; }
#define dev_err_ratelimited dev_err
static void (*usb_input_release)(void *);
static void (*probe_add_action)(void (*action)(void *), void *);
static int __attribute__((unused)) devm_add_action_or_reset(void *dev, void (*action)(void *), void *data)
{
    if (probe_add_action)
        probe_add_action(action, data);
    else {
        assert(!usb_input_release);
        usb_input_release = action;
    }
    return 0;
}
struct device { struct device *parent; bool board, supplier; u32 board_ua; int property_error; };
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
    unsigned int regs[0x2000], reads[0x2000], writes[0x2000];
    int read_fault, write_fault, read_errno;
    unsigned int read_fault_nth, write_fault_nth;
};
static void (*observe_write)(unsigned int addr, unsigned int val);
static int regmap_read(struct regmap *m, unsigned int addr, unsigned int *val)
{
    assert(addr < ARRAY_SIZE(m->regs)); m->reads[addr]++;
    if ((int)addr == m->read_fault &&
        (!m->read_fault_nth || m->reads[addr] == m->read_fault_nth))
        return m->read_errno;
    *val = m->regs[addr]; return 0;
}
static int regmap_write(struct regmap *m, unsigned int addr, unsigned int val)
{
    assert(addr < ARRAY_SIZE(m->regs)); m->writes[addr]++;
    if ((int)addr == m->write_fault &&
        (!m->write_fault_nth || m->writes[addr] == m->write_fault_nth))
        return -EIO;
    m->regs[addr] = val;
    if (observe_write)
        observe_write(addr, val);
    return 0;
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
    POWER_SUPPLY_PROP_MANUFACTURER, POWER_SUPPLY_PROP_MODEL_NAME, POWER_SUPPLY_PROP_CURRENT_MAX,
    POWER_SUPPLY_PROP_INPUT_CURRENT_LIMIT, POWER_SUPPLY_PROP_CHARGE_BEHAVIOUR, POWER_SUPPLY_PROP_HEALTH,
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
    POWER_SUPPLY_USB_TYPE_PD_DRP, POWER_SUPPLY_USB_TYPE_PD_SPR_AVS, POWER_SUPPLY_USB_TYPE_PD_PPS_SPR_AVS,
    POWER_SUPPLY_USB_TYPE_ACA, POWER_SUPPLY_USB_TYPE_APPLE_BRICK_ID,
};
union power_supply_propval { int intval; const char *strval; };
struct power_supply { void *drv_data; };
enum typec_cc_status { TYPEC_CC_OPEN, TYPEC_CC_RP_DEF, TYPEC_CC_RP_1_5, TYPEC_CC_RP_3_0 };
struct tcpc_dev { int (*get_current_limit)(struct tcpc_dev *); };
struct tcpm_port { struct tcpc_dev *tcpc; enum typec_cc_status cc1, cc2; bool polarity; };
struct pmic_typec { struct tcpc_dev tcpc; };
static int source_online, source_ua, source_type, source_error, notifications;
static int power_supply_get_property_from_supplier(struct power_supply *psy,
                  enum power_supply_property prop, union power_supply_propval *val)
{
    assert(psy);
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
struct smb_chip;
struct iio_channel;
static int smb_get_iio_chan(struct smb_chip *chip, struct iio_channel *chan, int *val)
{ return -EIO; }
static int smb_get_current_now(struct smb_chip *chip, int *val) { return -EIO; }
static int charger_status, charger_error;
static bool charger_live;
static int smb_get_prop_status(struct smb_chip *chip, int *val);
static int power_supply_get_property(struct power_supply *p,
                  enum power_supply_property prop, union power_supply_propval *val)
{
    if (charger_live) return smb_get_prop_status(p->drv_data, &val->intval);
    val->intval = charger_status; return charger_error;
}
struct qcom_fg_chip { struct device *dev; struct power_supply *chg_psy; };
#define ADC_RR_INT_RT_STS 0x210
#define ADC_RR_BT_MISS_BIT BIT(0)
static int __attribute__((unused)) qcom_fg_read(struct qcom_fg_chip *chip, u8 *val, u16 addr, int len)
{ return -EIO; }
static int fg_soc, fg_ua, fg_current_error, fg_capacity_error;
static int qcom_fg_get_capacity(struct qcom_fg_chip *c, int *val)
{ *val = fg_soc; return fg_capacity_error; }
static int qcom_fg_get_current(struct qcom_fg_chip *c, int *val)
{ *val = fg_ua; return fg_current_error; }
static int qcom_fg_get_voltage(struct qcom_fg_chip *c, int *val) { return -EIO; }
static int qcom_fg_get_temperature(struct qcom_fg_chip *c, int *val) { return -EIO; }
struct pm8xxx_rtc { struct device *dev; void *nvmem_cell; bool use_uefi, has_offset;
 u32 offset; };
static u32 raw_seconds, stored_offset;
static int backend_writes, backend_error;
static int pm8xxx_rtc_read_raw(struct pm8xxx_rtc *r, u32 *v) { *v = raw_seconds; return 0; }
#define CONFIG_EFI 1
#define IS_ENABLED(x) (x)
static int __attribute__((unused)) pm8xxx_rtc_lock_uefi_write(void) { return 0; }
static void __attribute__((unused)) efivar_unlock(void) { }
static int pm8xxx_rtc_write_nvmem_offset(struct pm8xxx_rtc *r, u32 v)
{ backend_writes++; if (!backend_error) stored_offset = v; return backend_error; }
static int pm8xxx_rtc_write_uefi_offset(struct pm8xxx_rtc *r, u32 v)
{ backend_writes++; if (!backend_error) stored_offset = v; return backend_error; }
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
    map.read_errno = -EIO;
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
    source_error = 0; queued = last_delay = errors = warnings = infos = notifications = 0;
    last_error[0] = last_info[0] = '\0'; charger_live = false;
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
static void fcc_step_cases(void)
{
    const struct smb_variant *variants[] = {
        &pmi8998_variant, &pm660_variant, &pm8150b_variant, &pm7250b_variant,
    };
    for (size_t i = 0; i < ARRAY_SIZE(variants); i++) {
        const struct smb_variant *v = variants[i];
        unsigned int step = v->fcc_step_ua;
        unsigned int limits[] = { step, 2 * step, 3 * step - 1, 3000000, 3024999 };
        reset(v); dev.board = true;
        for (size_t j = 0; j < ARRAY_SIZE(limits); j++) {
            dev.board_ua = limits[j];
            assert(smb_set_fast_charge_current(&chip, INT_MAX) == 0);
            assert(map.regs[FAST_CHARGE_CURRENT_CFG] == limits[j] / step);
        }
        unsigned int old = map.regs[FAST_CHARGE_CURRENT_CFG];
        dev.board_ua = step - 1;
        assert(smb_set_fast_charge_current(&chip, INT_MAX) == -EINVAL);
        assert(map.regs[FAST_CHARGE_CURRENT_CFG] == old);
    }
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
static void recovery_cases(void)
{
    /* First/second present, each supplier property and each ICL write. */
    unsigned int writes[] = { USBIN_LOAD_CFG, USBIN_CURRENT_LIMIT_CFG,
                             CMD_ICL_OVERRIDE, USBIN_CMD_IL };
    for (unsigned int fault = 0; fault < 7; fault++) {
        reset(&pm8150b_variant); dev.supplier = true;
        chip.icl_user_set = true; chip.icl_user_ua = 1000000;
        if (fault < 2) {
            map.read_fault = USBIN_INT_RT_STS;
            map.read_fault_nth = fault + 1;
        } else if (fault == 2) {
            source_error = -EIO;
        } else {
            map.write_fault = writes[fault - 3]; map.write_fault_nth = 1;
        }
        work();
        assert(queued == 1 && last_delay == 1000 && chip.status_retries == 1);
        assert(map.regs[USBIN_CMD_IL] & USBIN_SUSPEND_BIT);
        /* Consume only the timer the worker queued; no external event. */
        queued--; source_error = 0;
        work();
        assert(queued == 0 && chip.status_retries == 0);
        assert(limit() == 1000000 && chip.apsd_retries == 0);
    }
    reset(&pm8150b_variant); dev.supplier = true; source_error = -EIO;
    for (unsigned int i = 0; i < 100; i++) {
        queued = 0; work();
        unsigned int delay = i < 6 ? 1000U << i : 60000;
        assert(queued == 1 && last_delay == delay);
        assert(chip.status_retries <= 6 && limit() == 0);
    }
    /* Even a persistent suspend write error retains a recovery timer. */
    map.write_fault = USBIN_CMD_IL; work(); assert(last_delay == 60000);
    source_error = 0; map.write_fault = -1;
    map.regs[USBIN_INT_RT_STS] = 0; queued = 0; work();
    assert(chip.status_retries == 0 && limit() == 0 && queued == 0);
    smb_disable_status_change_work(&chip); queued = 0;
    source_error = -EIO; work(); smb_external_power_changed(&psy);
    assert(queued == 0 && chip.status_change_work.disabled);
}
static void default_rp_cases(void)
{
    const struct { unsigned int apsd; int ua; } bc12[] = {
        { 0, 500000 }, { CDP_CHARGER_BIT, 1500000 }, { DCP_CHARGER_BIT, 1500000 },
    };
    struct pmic_typec pmic = {0};
    struct tcpm_port port = { .tcpc = &pmic.tcpc, .cc1 = TYPEC_CC_RP_DEF };

    qcom_register_current_limit(&pmic);
    for (size_t i = 0; i < ARRAY_SIZE(bc12); i++) {
        reset(&pm8150b_variant); dev.supplier = true;
        source_ua = tcpm_get_current_limit(&port) * 1000;
        map.regs[APSD_RESULT_STATUS] = bc12[i].apsd;
        work();
        assert(limit() == bc12[i].ua);
    }
    source_type = POWER_SUPPLY_USB_TYPE_PD;
    source_ua = 500000; work(); assert(limit() == 500000);
    source_ua = 0; work(); assert(limit() == 0);
    source_type = POWER_SUPPLY_USB_TYPE_C;
    port.cc1 = TYPEC_CC_OPEN;
    source_ua = tcpm_get_current_limit(&port) * 1000;
    work(); assert(limit() == 0);
    port.cc1 = TYPEC_CC_RP_DEF;
    source_ua = tcpm_get_current_limit(&port) * 1000;
    source_online = 0; work(); assert(limit() == 0);
}
static void pd_type_cases(unsigned int advertised_types)
{
    const int pd_types[] = { POWER_SUPPLY_USB_TYPE_PD, POWER_SUPPLY_USB_TYPE_PD_PPS,
        POWER_SUPPLY_USB_TYPE_PD_DRP, POWER_SUPPLY_USB_TYPE_PD_SPR_AVS,
        POWER_SUPPLY_USB_TYPE_PD_PPS_SPR_AVS };
    union power_supply_propval val;

    for (size_t i = 0; i < ARRAY_SIZE(pd_types); i++) {
        reset(&pm8150b_variant); dev.supplier = true;
        source_type = pd_types[i]; source_ua = 2000000;
        map.regs[APSD_STATUS] = 0;
        assert(!smb_get_property(&psy, POWER_SUPPLY_PROP_USB_TYPE, &val));
        assert(val.intval == source_type && (advertised_types & BIT(val.intval)));
        work();
        assert(limit() == 2000000 && !queued && !map.writes[CMD_APSD]);
        assert(!map.reads[APSD_STATUS] && !map.reads[APSD_RESULT_STATUS]);
        map.regs[APSD_STATUS] = APSD_DTC_STATUS_DONE_BIT;
        map.regs[APSD_RESULT_STATUS] = DCP_CHARGER_BIT;
        assert(!smb_get_property(&psy, POWER_SUPPLY_PROP_USB_TYPE, &val));
        assert(val.intval == source_type);
        source_type = POWER_SUPPLY_USB_TYPE_C; source_ua = 500000;
        work(); assert(limit() == 1500000);
        assert(!smb_get_property(&psy, POWER_SUPPLY_PROP_USB_TYPE, &val));
        assert(val.intval == POWER_SUPPLY_USB_TYPE_DCP);
        source_online = 0;
        work(); assert(limit() == 0);
        assert(!smb_get_property(&psy, POWER_SUPPLY_PROP_USB_TYPE, &val));
        assert(val.intval == POWER_SUPPLY_USB_TYPE_UNKNOWN);
    }
}
static void usb_input_lifetime_cases(void)
{
    const int fail_at[] = { USBIN_CMD_IL, SMB5_TYPE_C_EXIT_STATE_CFG, -1 };

    for (size_t i = 0; i < ARRAY_SIZE(fail_at); i++) {
        reset(&pm8150b_variant);
        usb_input_release = NULL;
        map.write_fault = fail_at[i];
        map.write_fault_nth = 1;
        int rc = probe_init_usb_input(&chip, chip.variant);
        if (fail_at[i] < 0) {
            assert(rc == 0 && (map.regs[USBIN_CMD_IL] & USBIN_SUSPEND_BIT));
            work();
            assert(limit() == 1500000 && map.regs[CMD_ICL_OVERRIDE] & ICL_OVERRIDE_BIT);
            map.regs[CHARGING_ENABLE_CMD] = CHARGING_ENABLE_CMD_BIT;
            smb_disable_status_change_work(&chip);
        } else {
            assert(rc == -EIO);
        }
        assert(usb_input_release);
        usb_input_release(&chip);
        smb_disable_charging(&chip);
        assert(map.regs[USBIN_CMD_IL] & USBIN_SUSPEND_BIT);
        assert(!(map.regs[CMD_ICL_OVERRIDE] & ICL_OVERRIDE_BIT));
        assert(!(map.regs[USBIN_LOAD_CFG] & ICL_OVERRIDE_AFTER_APSD_BIT));
        assert(!(map.regs[CHARGING_ENABLE_CMD] & CHARGING_ENABLE_CMD_BIT));
    }
    reset(&pmi8998_variant); usb_input_release = NULL;
    assert(probe_init_usb_input(&chip, chip.variant) == 0 && !usb_input_release);
}
static void inject_aicl_error(bool fail_read)
{
    unsigned int reg = SMB_POWER_PATH_STATUS(&chip);

    map.regs[reg] = P_PATH_USE_USBIN_BIT | P_PATH_VALID_INPUT_POWER_SOURCE_STS_BIT;
    if (fail_read) {
        map.read_fault = reg;
        map.read_fault_nth = 1;
    } else {
        map.write_fault = AICL_CMD;
        map.write_fault_nth = 1;
    }
}
static void aicl_error_cases(void)
{
    for (int fail_read = 0; fail_read <= 1; fail_read++) {
        reset(&pm8150b_variant);
        chip.ready = false;
        inject_aicl_error(fail_read);
        assert(probe_enable_charger(&chip) == -EIO);
        assert(!chip.ready && !map.regs[CHARGING_ENABLE_CMD]);

        reset(&pm8150b_variant);
        chip.icl_user_set = true;
        chip.icl_user_ua = 1000000;
        inject_aicl_error(fail_read);
        assert(smb_set_user_current_limit(&chip, 500000) == -EIO);
        assert(chip.icl_user_ua == 1000000 && limit() == 0 && queued == 1);
        queued--; work();
        assert(map.regs[AICL_CMD] & RESTART_AICL_BIT);
        assert(limit() == 1000000 && !queued && chip.status_retries == 0);

        reset(&pm8150b_variant);
        inject_aicl_error(fail_read);
        work();
        assert(limit() == 0 && queued == 1 && chip.status_retries == 1);
        queued--; work();
        assert(limit() == 1500000 && !queued && chip.status_retries == 0);
        assert(map.regs[AICL_CMD] & RESTART_AICL_BIT);
    }
}
static void apsd_cases(void)
{
    reset(&pm8150b_variant); map.regs[APSD_STATUS] = 0;
#ifdef HAS_APSD_SOURCE_IRQ
    chip.apsd_irq = 7;
#endif
    for (unsigned int i = 0; i < SMB_APSD_MAX_RETRIES; i++) {
        work(); assert(last_delay == (1000U << i)); assert(limit() == 500000);
    }
    for (int i = 0; i < 8; i++) work();
    assert(queued == SMB_APSD_MAX_RETRIES);
    assert(map.writes[CMD_APSD] == SMB_APSD_MAX_RETRIES && warnings == 1);
    smb_handle_usb_plugin(0, &chip); assert(chip.apsd_retries == 0);
    map.write_fault = CMD_APSD;
    map.write_fault_nth = map.writes[CMD_APSD] + 1;
    queued = 0; work();
    assert(errors == 1 && queued == 1 && limit() == 500000);
    queued--; work(); assert(queued == 1 && chip.status_retries == 0);
    queued--; map.regs[APSD_STATUS] = APSD_DTC_STATUS_DONE_BIT;
    work(); assert(chip.apsd_retries == 0 && limit() == 1500000);
}
static void apsd_late_cases(void)
{
    reset(&pm8150b_variant); map.regs[APSD_STATUS] = 0;
    for (unsigned int i = 0; i < SMB_APSD_MAX_RETRIES; i++) {
        work(); assert(queued == 1); queued--;
    }
    work();
    assert(queued == 1 && last_delay >= 10000 && limit() == 500000);
    assert(map.writes[CMD_APSD] == SMB_APSD_MAX_RETRIES);
    map.regs[APSD_STATUS] = APSD_DTC_STATUS_DONE_BIT;
    queued--; work(); assert(!queued && limit() == 1500000);
    assert(map.writes[CMD_APSD] == SMB_APSD_MAX_RETRIES);

#ifdef HAS_APSD_SOURCE_IRQ
    reset(&pm8150b_variant); map.regs[APSD_STATUS] = 0; chip.apsd_irq = 7;
    for (unsigned int i = 0; i < SMB_APSD_MAX_RETRIES; i++) {
        work(); assert(queued == 1); queued--;
    }
    work(); assert(!queued && limit() == 500000);
    map.regs[APSD_STATUS] = APSD_DTC_STATUS_DONE_BIT;
    assert(smb_handle_usb_source_change(7, &chip) == IRQ_HANDLED && queued == 1);
    queued--; work(); assert(!queued && limit() == 1500000);
#endif
}
static void health_cases(void)
{
    int val = -1;
    reset(&pm8150b_variant);
    assert(smb5_get_prop_health(&chip, &val) == 0 && val == POWER_SUPPLY_HEALTH_GOOD);
    assert(map.reads[BATTERY_CHARGER_STATUS_2] == 1);
    assert(map.reads[BATTERY_CHARGER_STATUS_7] == 1);
    map.regs[BATTERY_CHARGER_STATUS_2] = BIT(1);
    for (int i = 0; i < 5; i++) {
        assert(smb5_get_prop_health(&chip, &val) == 0 && val == POWER_SUPPLY_HEALTH_OVERVOLTAGE);
    }
    assert(map.reads[BATTERY_CHARGER_STATUS_2] == 6);
    assert(map.reads[BATTERY_CHARGER_STATUS_7] == 1 && errors == 0);
    map.regs[BATTERY_CHARGER_STATUS_2] = 0;
    map.read_fault = BATTERY_CHARGER_STATUS_7;
    assert(smb5_get_prop_health(&chip, &val) == -EIO);
    map.write_fault = CHARGING_ENABLE_CMD; errors = 0;
    smb_disable_charging(&chip); assert(errors == 1);
}
static void ov_cases(void)
{
    const struct smb_variant *variants[] = { &pmi8998_variant, &pm8150b_variant };
    for (size_t i = 0; i < ARRAY_SIZE(variants); i++) {
        reset(variants[i]); chip.base = 0x1000;
        unsigned int status2 = chip.base + BATTERY_CHARGER_STATUS_2;
        unsigned int status7 = chip.base + BATTERY_CHARGER_STATUS_7;
        unsigned int ov_bit = chip.gen == SMB2 ? BIT(5) : BIT(1);
        assert(status2 == 0x1007 && status7 == 0x100d);
        int val = -1;
        /* Numeric register vectors are independent of the driver's OV macros. */
        map.regs[status2] = ov_bit;
        assert(smbx_bat_ov_status(&chip) == 1);
        assert(smb_get_prop_health(&chip, &val) == 0 && val == POWER_SUPPLY_HEALTH_OVERVOLTAGE);
        smb_handle_batt_overvoltage(0, &chip);
        assert(errors == 1 && infos == 0 && notifications == 1);
        assert(!strcmp(last_error, "battery overvoltage detected\n"));
        if (chip.gen == SMB5) {
            map.regs[status7] = BIT(1); /* Temperature AFP is not OV. */
            assert(smb_get_prop_health(&chip, &val) == 0 && val == POWER_SUPPLY_HEALTH_OVERVOLTAGE);
            map.regs[status2] = 0;
            assert(smbx_bat_ov_status(&chip) == 0);
            assert(smb_get_prop_health(&chip, &val) == 0 && val == POWER_SUPPLY_HEALTH_GOOD);
            map.regs[status2] = ov_bit;
            map.regs[status7] = BIT(3) | BIT(2) | BIT(1);
        } else {
            map.regs[status2] |= BIT(0) | BIT(1);
        }
        assert(smb_get_prop_health(&chip, &val) == 0 && val == POWER_SUPPLY_HEALTH_OVERVOLTAGE);
        map.regs[status2] = 0; map.regs[status7] = 0;
        assert(smbx_bat_ov_status(&chip) == 0);
        assert(smb_get_prop_health(&chip, &val) == 0 && val == POWER_SUPPLY_HEALTH_GOOD);
        smb_handle_batt_overvoltage(0, &chip);
        assert(errors == 1 && infos == 1 && notifications == 2);
        assert(!strcmp(last_info, "battery overvoltage cleared\n"));
        for (int bit = 0; bit < 4; bit++) {
            unsigned int addr = chip.gen == SMB2 ? status2 : status7;
            unsigned int shift = chip.gen == SMB2 ? 0 : 2;
            int expected[] = { POWER_SUPPLY_HEALTH_COLD, POWER_SUPPLY_HEALTH_OVERHEAT,
                               POWER_SUPPLY_HEALTH_COOL, POWER_SUPPLY_HEALTH_WARM };
            map.regs[addr] = BIT(bit + shift);
            assert(smb_get_prop_health(&chip, &val) == 0 && val == expected[bit]);
        }
        map.regs[status2] = 0; map.regs[status7] = 0;
        int failures[] = { -EIO, -ETIMEDOUT };
        for (size_t j = 0; j < ARRAY_SIZE(failures); j++) {
            map.read_fault = status2; map.read_errno = failures[j]; val = -1;
            assert(smbx_bat_ov_status(&chip) == failures[j]);
            assert(smb_get_prop_health(&chip, &val) == failures[j] && val == -1);
            smb_handle_batt_overvoltage(0, &chip);
            assert(infos == 1 && notifications == 2);
            assert(strstr(last_error, "Couldn't read battery OV status rc="));
            if (chip.gen == SMB5) {
                map.read_fault = status7; val = -1;
                assert(smb_get_prop_health(&chip, &val) == failures[j] && val == -1);
                /* A known OV takes priority without an unnecessary temperature read. */
                map.regs[status2] = ov_bit;
                assert(smb_get_prop_health(&chip, &val) == 0 && val == POWER_SUPPLY_HEALTH_OVERVOLTAGE);
                map.regs[status2] = 0;
            }
        }
    }
}
static void probe_until_init(const struct smb_variant *variant);
static void recharge_cases(void)
{
    const struct smb_variant *variants[] = { &pmi8998_variant, &pm8150b_variant };
    for (size_t i = 0; i < ARRAY_SIZE(variants); i++) {
        /* Exercise every inherited byte, including unknown/reserved SMB5 bits. */
        for (unsigned int initial = 0; initial <= 0xff; initial++) {
            reset(variants[i]);
            map.regs[0x51] = initial; map.regs[0x6b] = initial;
            probe_until_init(variants[i]);
            if (chip.gen == SMB5) assert(map.regs[0x51] == initial);
            else assert(map.regs[0x51] == (initial & ~BIT(7)));
            assert(smb_init_hw(&chip, chip.variant->init_seq, chip.variant->init_seq_len) == 0);
            if (chip.gen == SMB5) {
                assert((map.regs[0x51] & 0x06) == 0x06);
                assert((map.regs[0x51] & 0xf8) == (initial & 0xf8));
                assert((map.regs[0x51] & BIT(0)) == BIT(0));
                assert(map.regs[0x7d] == 0xfa);
                assert((map.regs[0x6b] & 0x0c) == 0); /* SOC: one sample. */
                assert((map.regs[0x6b] & ~0x0cU) == (initial & ~0x0cU));
            } else {
                assert(map.regs[0x51] == 1);
                assert((map.regs[0x7d] & 0x06) == 0x02);
                assert(map.regs[0x6b] == initial);
            }
            assert(map.regs[CHARGING_ENABLE_CMD] == 0);
        }
        unsigned int addrs[] = { 0x51, 0x7d, 0x6b };
        for (size_t j = 0; j < ARRAY_SIZE(addrs); j++) {
            if (chip.gen == SMB2 && addrs[j] == 0x6b) continue;
            reset(variants[i]); map.write_fault = addrs[j];
            assert(smb_init_hw(&chip, chip.variant->init_seq, chip.variant->init_seq_len) == -EIO);
        }
    }
}
static void status_cases(const struct smb_variant *v)
{
    const int smb2_expected[] = {
        POWER_SUPPLY_STATUS_CHARGING, POWER_SUPPLY_STATUS_CHARGING,
        POWER_SUPPLY_STATUS_CHARGING, POWER_SUPPLY_STATUS_CHARGING,
        POWER_SUPPLY_STATUS_CHARGING, POWER_SUPPLY_STATUS_FULL,
        POWER_SUPPLY_STATUS_FULL, POWER_SUPPLY_STATUS_NOT_CHARGING,
    };
    const int smb5_expected[] = {
        POWER_SUPPLY_STATUS_NOT_CHARGING, POWER_SUPPLY_STATUS_CHARGING,
        POWER_SUPPLY_STATUS_CHARGING, POWER_SUPPLY_STATUS_CHARGING,
        POWER_SUPPLY_STATUS_CHARGING, POWER_SUPPLY_STATUS_FULL,
        POWER_SUPPLY_STATUS_NOT_CHARGING, POWER_SUPPLY_STATUS_NOT_CHARGING,
    };
    reset(v);
    struct qcom_fg_chip fg = { .chg_psy = &psy };
    struct power_supply battery = { .drv_data = &fg };
    union power_supply_propval val;
    const int *expected = chip.gen == SMB2 ? smb2_expected : smb5_expected;
    unsigned int path = SMB_POWER_PATH_STATUS(&chip);
    for (unsigned int state = 0; state < 8; state++) {
        map.regs[BATTERY_CHARGER_STATUS_1] = 0x40 | state;
        map.regs[path] = P_PATH_USE_USBIN_BIT | P_PATH_VALID_INPUT_POWER_SOURCE_STS_BIT;
        int status = -1;
        assert(smb_get_prop_status(&chip, &status) == 0 && status == expected[state]);
        charger_live = true;
        for (fg_soc = 0; fg_soc <= 100; fg_soc += 100) {
            /* A valid charger status wins even over contradicting FG current. */
            for (fg_ua = -100000; fg_ua <= 100000; fg_ua += 100000) {
                assert(qcom_fg_get_property(&battery, POWER_SUPPLY_PROP_STATUS, &val) == 0);
                assert(val.intval == expected[state]);
            }
        }
        map.regs[BATTERY_CHARGER_STATUS_2] = chip.gen == SMB2 ? BIT(5) : BIT(1);
        assert(smb_get_prop_status(&chip, &status) == 0 && status == POWER_SUPPLY_STATUS_NOT_CHARGING);
        map.regs[BATTERY_CHARGER_STATUS_2] = 0;
        map.regs[path] = 0;
        assert(smb_get_prop_status(&chip, &status) == 0 && status == POWER_SUPPLY_STATUS_DISCHARGING);
    }
    map.regs[path] = P_PATH_USE_USBIN_BIT | P_PATH_VALID_INPUT_POWER_SOURCE_STS_BIT;
    unsigned int faults[] = { path, BATTERY_CHARGER_STATUS_1, BATTERY_CHARGER_STATUS_2 };
    for (size_t i = 0; i < ARRAY_SIZE(faults); i++) {
        int status = -1;
        map.read_fault = faults[i]; map.read_errno = -ETIMEDOUT;
        assert(smb_get_prop_status(&chip, &status) == -ETIMEDOUT && status == -1);
    }
}
static void pause_status(void)
{
    reset(&pm8150b_variant);
    struct qcom_fg_chip fg = { .chg_psy = &psy };
    struct power_supply battery = { .drv_data = &fg };
    union power_supply_propval val;
    map.regs[SMB_POWER_PATH_STATUS(&chip)] =
        P_PATH_USE_USBIN_BIT | P_PATH_VALID_INPUT_POWER_SOURCE_STS_BIT;
    map.regs[BATTERY_CHARGER_STATUS_1] = 6;
    charger_live = true; fg_soc = 1; fg_ua = -100000;
    assert(qcom_fg_get_property(&battery, POWER_SUPPLY_PROP_STATUS, &val) == 0);
    switch (val.intval) {
    case POWER_SUPPLY_STATUS_CHARGING: puts("Charging"); break;
    case POWER_SUPPLY_STATUS_FULL: puts("Full"); break;
    case POWER_SUPPLY_STATUS_NOT_CHARGING: puts("Not charging"); break;
    case POWER_SUPPLY_STATUS_DISCHARGING: puts("Discharging"); break;
    default: assert(false);
    }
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
    struct pm8xxx_rtc backends[] = { { .nvmem_cell = &map }, { .use_uefi = true } };

    raw_seconds = 1700000000;
    for (size_t i = 0; i < ARRAY_SIZE(backends); i++) {
        struct pm8xxx_rtc *rtc = &backends[i];

        stored_offset = 42;
        backend_writes = 0;
        backend_error = -EIO;
        assert(pm8xxx_rtc_update_offset(rtc, raw_seconds) == -EIO);
        assert(backend_writes == 1 && stored_offset == 42 && !rtc->has_offset);

        backend_error = 0;
        assert(!pm8xxx_rtc_update_offset(rtc, raw_seconds));
        assert(backend_writes == 2 && stored_offset == 0 && rtc->has_offset);
        assert(!pm8xxx_rtc_update_offset(rtc, raw_seconds) && backend_writes == 2);

        for (int delta = -1; delta <= 1; delta += 2) {
            u32 expected = (u32)delta;
            int previous_writes = backend_writes;

            backend_error = -EIO;
            assert(pm8xxx_rtc_update_offset(rtc, raw_seconds + expected) == -EIO);
            assert(backend_writes == previous_writes + 1 && stored_offset == 0);
            assert(rtc->offset == 0 && rtc->has_offset);
            backend_error = 0;
            assert(!pm8xxx_rtc_update_offset(rtc, raw_seconds + expected));
            assert(backend_writes == previous_writes + 2 && stored_offset == expected);
            assert(rtc->offset == expected && rtc->has_offset);
            assert(!pm8xxx_rtc_update_offset(rtc, raw_seconds));
        }
    }
    struct pm8xxx_rtc raw = { .has_offset = true };
    assert(pm8xxx_rtc_update_offset(&raw, raw_seconds) == -ENODEV);
}
static void probe_safety_cases(void);
int main(int argc, char **argv)
{
    assert(argc == 2);
    if (!strcmp(argv[1], "fcc")) fcc_cases();
    else if (!strcmp(argv[1], "fcc-step")) fcc_step_cases();
    else if (!strcmp(argv[1], "float-voltage")) float_voltage_cases();
    else if (!strcmp(argv[1], "protection")) protection_cases();
    else if (!strcmp(argv[1], "budget")) budget_cases();
    else if (!strcmp(argv[1], "apsd")) apsd_cases();
    else if (!strcmp(argv[1], "apsd-late")) apsd_late_cases();
    else if (!strcmp(argv[1], "recovery")) recovery_cases();
    else if (!strcmp(argv[1], "default-rp")) default_rp_cases();
    else if (!strcmp(argv[1], "pd-type")) pd_type_cases(usb_types);
    else if (!strcmp(argv[1], "usb-input-lifetime")) usb_input_lifetime_cases();
    else if (!strcmp(argv[1], "aicl-errors")) aicl_error_cases();
    else if (!strcmp(argv[1], "probe")) probe_safety_cases();
    else if (!strcmp(argv[1], "health")) health_cases();
    else if (!strcmp(argv[1], "ov")) ov_cases();
    else if (!strcmp(argv[1], "recharge")) recharge_cases();
    else if (!strcmp(argv[1], "status-smb2")) status_cases(&pmi8998_variant);
    else if (!strcmp(argv[1], "status-smb5")) status_cases(&pm8150b_variant);
    else if (!strcmp(argv[1], "pause-status")) pause_status();
    else if (!strcmp(argv[1], "fg")) fg_cases();
    else if (!strcmp(argv[1], "rtc")) rtc_cases();
    else return 2;
    return 0;
}
'''


PROBE_SUPPLIERS = r'''
struct platform_device { struct device dev; const char *name; };
struct power_supply_config { void *drv_data, *fwnode; };
struct power_supply_desc { const char *name; };
struct power_supply_battery_info {
    int constant_charge_current_max_ua, constant_charge_voltage_max_uv, voltage_max_design_uv;
};
static const struct power_supply_desc smb_psy_desc;
#define GFP_KERNEL 0
#define IRQF_ONESHOT 1
#define ERR_PTR(e) ((void *)(intptr_t)(e))
#define PTR_ERR(p) ((int)(intptr_t)(p))
#define IS_ERR(p) ((uintptr_t)(p) >= (uintptr_t)-4095)
#define to_platform_device(d) container_of(d, struct platform_device, dev)
#define INIT_DELAYED_WORK(w, fn) (probe_work_initialized = true)
static const struct smb_variant *probe_variant;
static struct { void (*action)(void *); void *data; } probe_actions[4];
static int probe_depth, probe_iio, probe_irqs, probe_on;
static bool probe_work_initialized, probe_published;
static int defer_iio;
static bool fail_register, fail_irq, fail_wake;
static struct power_supply_desc probe_desc;

static void record_action(void (*action)(void *), void *data)
{
    assert(probe_depth < ARRAY_SIZE(probe_actions));
    probe_actions[probe_depth++] = (typeof(probe_actions[0])){ action, data };
}

static void record_charge_write(unsigned int addr, unsigned int val)
{
    if (addr != CHARGING_ENABLE_CMD || !(val & CHARGING_ENABLE_CMD_BIT))
        return;
    probe_on++;
    assert(probe_published && probe_irqs >= 3 && !chip.ready);
    assert(map.writes[FAST_CHARGE_CURRENT_CFG] && map.writes[FLOAT_VOLTAGE_CFG]);
    assert(map.writes[AICL_RERUN_TIME_CFG] && map.writes[USBIN_CURRENT_LIMIT_CFG]);
}

static void *devm_kzalloc(struct device *d, size_t size, int flags)
{
    if (size == sizeof(chip)) {
        memset(&chip, 0, sizeof(chip));
        return &chip;
    }
    assert(size == sizeof(probe_desc));
    return &probe_desc;
}
static struct regmap *dev_get_regmap(struct device *d, void *unused) { return &map; }
static const void *device_get_match_data(struct device *d) { return probe_variant; }
static void mutex_init(struct mutex *m) { m->held = false; }
static void *dev_fwnode(struct device *d) { return d; }
static const char *devm_kasprintf(struct device *d, int flags, const char *fmt, const char *name)
{
    return name;
}
static struct iio_channel *devm_iio_channel_get(struct device *d, const char *name)
{
    assert(!strcmp(name, probe_iio++ ? "usbin_i" : "usbin_v"));
    assert(!probe_depth && !map.writes[CHARGING_ENABLE_CMD]);
    return probe_iio == defer_iio ? ERR_PTR(-EPROBE_DEFER) : (void *)d;
}
static void unpublish_supply(void *data)
{
    assert(chip.status_change_work.disabled);
    probe_published = false;
}
static struct power_supply *devm_power_supply_register(struct device *d,
                    struct power_supply_desc *desc, struct power_supply_config *cfg)
{
    union power_supply_propval val;

    assert(probe_iio == 2 && probe_work_initialized && !chip.ready);
    assert(!(map.regs[CHARGING_ENABLE_CMD] & CHARGING_ENABLE_CMD_BIT));
    assert(map.writes[WD_CFG] && !(map.regs[WD_CFG] & SMB_WATCHDOG_ENABLE_MASK));
    if (fail_register)
        return ERR_PTR(-EIO);
    probe_published = true;
    record_action(unpublish_supply, &psy);
    psy.drv_data = cfg->drv_data;
    assert(!chip.chg_psy);
    assert(smb_get_property(&psy, POWER_SUPPLY_PROP_CURRENT_MAX, &val) == -EAGAIN);
    assert(smb_get_property(&psy, POWER_SUPPLY_PROP_USB_TYPE, &val) == -EAGAIN);
    return &psy;
}
static int power_supply_get_battery_info(struct power_supply *p,
                                         struct power_supply_battery_info **info)
{
    static struct power_supply_battery_info pack = { 1800000, 4200000, 4200000 };
    assert(probe_published);
    *info = &pack;
    return 0;
}
static void power_supply_put_battery_info(struct power_supply *p,
                                         struct power_supply_battery_info *info) {}
static int platform_get_irq_byname_optional(struct platform_device *p, const char *name)
{
    return fail_irq ? -EIO : probe_irqs + 1;
}
static int devm_request_threaded_irq(struct device *d, int irq, void *top,
                        irqreturn_t (*handler)(int, void *), int flags, const char *name, void *data)
{
    assert(probe_published && !chip.ready);
    assert(!(map.regs[CHARGING_ENABLE_CMD] & CHARGING_ENABLE_CMD_BIT));
    assert(irq == ++probe_irqs && data == &chip && handler);
    return 0;
}
static irqreturn_t smb_handle_usb_icl_change(int irq, void *data) { return IRQ_HANDLED; }
static void devm_device_init_wakeup(struct device *d) {}
static int devm_pm_set_wake_irq(struct device *d, int irq)
{
    assert(irq && irq == chip.cable_irq);
    return fail_wake ? -EIO : 0;
}
'''

PROBE_CASES = r'''
static void probe_until_init(const struct smb_variant *variant)
{
    struct device parent = {};
    struct platform_device pdev = { .dev.parent = &parent, .name = "fixture" };

    probe_variant = variant;
    probe_depth = probe_iio = 0;
    map.write_fault = variant->init_seq[0].addr;
    probe_add_action = record_action;
    assert(smb_probe(&pdev) == -EIO && probe_iio == 2);
    map.write_fault = -1;
    while (probe_depth) {
        probe_depth--;
        probe_actions[probe_depth].action(probe_actions[probe_depth].data);
    }
    chip.dev = &dev;
    probe_add_action = NULL;
}

static void probe_safety_cases(void)
{
    const struct smb_variant *variants[] = { &pmi8998_variant, &pm8150b_variant };
    enum {
        OK, IIO_V_DEFER, IIO_I_DEFER, DISABLE_FAIL, INIT_FAIL, PUBLISH_FAIL,
        FCC_FAIL, PROTECTION_FAIL, IRQ_FAIL, WAKE_FAIL, AICL_FAIL, BUDGET_FAIL,
        LIMIT_FAIL, ENABLE_FAIL,
    };
    for (size_t i = 0; i < ARRAY_SIZE(variants); i++) {
        for (int fault = OK; fault <= ENABLE_FAIL; fault++) {
            struct device parent = {};
            struct platform_device pdev = { .name = "fixture" };

            reset(variants[i]);
            pdev.dev = dev;
            pdev.dev.parent = &parent;
            pdev.dev.supplier = true;
            probe_variant = variants[i];
            probe_depth = probe_iio = probe_irqs = probe_on = 0;
            probe_published = probe_work_initialized = false;
            defer_iio = fault == IIO_V_DEFER ? 1 : fault == IIO_I_DEFER ? 2 : 0;
            fail_register = fault == PUBLISH_FAIL;
            fail_irq = fault == IRQ_FAIL;
            fail_wake = fault == WAKE_FAIL;
            source_error = fault == BUDGET_FAIL ? -EIO : 0;
            map.regs[CHARGING_ENABLE_CMD] = CHARGING_ENABLE_CMD_BIT;
            map.regs[WD_CFG] = SMB_WATCHDOG_ENABLE_MASK;
            observe_write = record_charge_write;
            probe_add_action = record_action;

            if (fault == DISABLE_FAIL || fault == ENABLE_FAIL) {
                map.write_fault = CHARGING_ENABLE_CMD;
                map.write_fault_nth = fault == DISABLE_FAIL ? 1 : 2;
            } else if (fault == INIT_FAIL) {
                map.write_fault = WD_CFG;
            } else if (fault == FCC_FAIL) {
                map.write_fault = FAST_CHARGE_CURRENT_CFG;
            } else if (fault == PROTECTION_FAIL) {
                map.read_fault = FLOAT_VOLTAGE_CFG;
                map.read_fault_nth = 2;
            } else if (fault == AICL_FAIL) {
                map.write_fault = AICL_RERUN_TIME_CFG;
                map.write_fault_nth = probe_variant->gen == SMB2 ? 2 : 1;
            } else if (fault == LIMIT_FAIL) {
                map.write_fault = USBIN_CURRENT_LIMIT_CFG;
            }

            int rc = smb_probe(&pdev);
            if (defer_iio) {
                assert(rc == -EPROBE_DEFER && probe_iio == defer_iio);
                assert(!probe_depth && !probe_published && !probe_on && !chip.ready);
                for (size_t addr = 0; addr < ARRAY_SIZE(map.writes); addr++)
                    assert(!map.writes[addr]);
                assert(map.regs[CHARGING_ENABLE_CMD] & CHARGING_ENABLE_CMD_BIT);
                continue;
            }
            if (fault == PROTECTION_FAIL)
                assert(rc == -EIO && !probe_on);
            assert(rc == (fault ? -EIO : 0));
            assert(probe_on == (fault == OK));
            assert(chip.ready == (fault == OK) && chip.probe_done == (fault == OK));
            assert(queued == (fault == OK));
            if (fault == OK) {
                union power_supply_propval val;

                assert(!smb_get_property(&psy, POWER_SUPPLY_PROP_USB_TYPE, &val));
                assert(val.intval == POWER_SUPPLY_USB_TYPE_C);
            }
            if (probe_published != (fault >= FCC_FAIL || fault == OK))
                fprintf(stderr, "generation %d fault %d publication %d\n",
                        chip.gen, fault, probe_published);
            assert(probe_published == (fault >= FCC_FAIL || fault == OK));
            while (probe_depth) {
                probe_depth--;
                probe_actions[probe_depth].action(probe_actions[probe_depth].data);
            }
            assert(!probe_published);
            assert(!(map.regs[CHARGING_ENABLE_CMD] & CHARGING_ENABLE_CMD_BIT));
            if (probe_variant->gen == SMB5 && fault != DISABLE_FAIL)
                assert(map.regs[USBIN_CMD_IL] & USBIN_SUSPEND_BIT);
        }
    }
    probe_add_action = NULL;
    observe_write = NULL;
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
        math = (ROOT / "include/linux/math.h").read_text()
        pieces.extend(macro(math, name) for name in ("__round_mask", "round_down", "rounddown"))
        pieces.append(source[source.index("#define SMB_STATUS_BLOCK_OFFSET"):
                             source.index("struct smb_init_register {")])
        for item in ("struct smb_init_register {", "struct smb_chip {",
                     "struct smb_variant {"):
            pieces.append(declaration(source, item))
        if 'struct smb_input_state {' in source:
            pieces.append(declaration(source, 'struct smb_input_state {'))
        pieces.append(function(source, "smbx_bat_ov_status"))
        pieces.append('struct smb_chip;\nstatic void smb_retry_input_limit(struct smb_chip *chip);'
                      if 'static void smb_retry_input_limit(' in source else '')
        if 'static void smb_schedule_status_retry(' in source:
            pieces.append(function(source, 'smb_schedule_status_retry'))
        for name in re.findall(r"^static int (smb[25]_decode_status)\(", source, re.M):
            pieces.append(function(source, name))
        for name in (
            "smb_get_prop_usb_online", "smb_get_usb_present", "smb_apsd_get_charger_type",
            "smb_usb_type_current_ua", "smb_get_input_state", "smb_get_current_max_apsd",
            "smb_get_current_max", "smb_get_usb_type", "smb_get_configured_current_limit",
            "smb_run_aicl", "smb_set_current_limit", "smb_set_user_current_limit",
            "smb_disable_status_change_work", "smb_status_change_work", "smb_get_prop_status",
            "smb2_get_prop_health", "smb5_get_prop_health", "smb_get_prop_health",
            "smb_handle_batt_overvoltage",
            "smb_get_charge_behaviour", "smb_set_charge_behaviour", "smb_get_property",
            "smb_handle_usb_plugin", "smb_external_power_changed",
        ):
            if name in ('smb_get_input_state', 'smb_get_current_max_apsd', 'smb_get_usb_type') and f'static int {name}(' not in source:
                continue
            pieces.append(function(source, name))
        if 'static void smb_retry_input_limit(' in source:
            pieces.append(function(source, 'smb_retry_input_limit'))
        probe = function(source, "smb_probe")
        for name in ("smb2_init_seq", "smb5_init_seq"):
            pieces.append(declaration(source, "static const struct smb_init_register " + name))
        for name in ("pmi8998", "pm660", "pm8150b", "pm7250b"):
            pieces.append(declaration(source, "static const struct smb_variant " + name))
        for name in ("smb_init_hw", "smb_set_float_voltage", "smb_set_fast_charge_current", "smb_check_charge_config",
                     "smb_disable_charging"):
            pieces.append(function(source, name))
        init_start = probe.index('\n\tif (chip->gen == SMB5) {',
                                 probe.index('Couldn\'t get usbin_i IIO channel'))
        init_end = probe.index('\n\tsupply_config.drv_data', init_start)
        if 'static void smb5_release_usb_input(' in source:
            pieces.append(function(source, 'smb5_release_usb_input'))
        pieces.append('static int probe_init_usb_input(struct smb_chip *chip,\n'
                      'const struct smb_variant *variant)\n{\nint rc;\n' +
                      probe[init_start:init_end] + '\nreturn 0;\n}')
        enable_start = probe.index('\n\tmutex_lock', probe.index('Publish readiness'))
        enable_end = probe.index('\n\t/* Initialise charger state', enable_start)
        pieces.append('static int probe_enable_charger(struct smb_chip *chip)\n'
                      '{\nint rc, current_ua;\n' +
                      probe[enable_start:enable_end] + '\nreturn 0;\n}')
        pieces.append(function((ROOT / "drivers/power/supply/qcom_fg.c").read_text(),
                               "qcom_fg_get_property"))
        tcpm = ROOT / 'drivers/usb/typec/tcpm'
        pieces.append(function((tcpm / 'tcpm.c').read_text(), 'tcpm_get_current_limit'))
        port = (tcpm / 'qcom/qcom_pmic_typec_port.c').read_text()
        port_probe = importlib.import_module('test-rest-fixes').function(
            'drivers/usb/typec/tcpm/qcom/qcom_pmic_typec_port.c',
            'qcom_pmic_typec_port_probe', static=False)
        wiring = re.search(r'\btcpm->tcpc\.get_current_limit\s*=\s*(\w+);', port_probe)
        if wiring:
            pieces.append(function(port, wiring[1]))
        pieces.append('static void qcom_register_current_limit(struct pmic_typec *tcpm)\n'
                      '{\n' + (wiring[0] if wiring else '') + '\n}')
        usb_types = re.search(r'\.usb_types\s*=\s*([^,]+),', source)[1]
        pieces.append(f'static const unsigned int usb_types = {usb_types};')
        if 'static irqreturn_t smb_handle_usb_source_change(' in source:
            pieces.append('#define HAS_APSD_SOURCE_IRQ\n' +
                          function(source, 'smb_handle_usb_source_change'))
        for name in ("pm8xxx_rtc_write_offset", "pm8xxx_rtc_update_offset"):
            pieces.append(function((ROOT / "drivers/rtc/rtc-pm8xxx.c").read_text(), name))
        pieces.extend((CASES, PROBE_SUPPLIERS, function(source, "smb_init_irq"),
                       probe, PROBE_CASES))
        cls.probe = probe
        harness = Path(cls.workspace.name) / "power.c"
        cls.harness = "\n\n".join(pieces)
        cls.binary = cls.compile_harness(harness, cls.harness)

    @staticmethod
    def compile_harness(harness, source):
        harness.write_text(source)
        binary = harness.with_suffix("")
        run_command(["cc", "-std=gnu11", "-Wall", "-Wextra", "-Werror",
                        "-Wno-unused-parameter", "-Wno-sign-compare",
                        str(harness), "-o", str(binary)], check=True, timeout=60)
        return binary

    def run_case(self, case):
        run_command([str(self.binary), case], check=True)

    def test_fcc_bounds_and_missing_metadata(self):
        self.run_case("fcc")

    def test_fcc_minimum_steps_and_exact_and_inexact_multiples(self):
        self.run_case("fcc-step")

    def test_float_voltage_selectors_and_bounds(self):
        self.run_case("float-voltage")

    def test_required_protection_and_read_failures(self):
        self.run_case("protection")

    def test_tcpm_budget_reductions_standby_detach_and_user_cap(self):
        self.run_case("budget")

    def test_qcom_default_rp_uses_bc12_without_overriding_pd_or_detach(self):
        self.run_case("default-rp")

    def test_charger_reports_pd_without_accessing_apsd(self):
        self.run_case("pd-type")

    def test_bounded_apsd_retries_and_write_failure(self):
        self.run_case("apsd")

    def test_late_apsd_result_reaches_the_input_limit(self):
        self.run_case("apsd-late")

    def test_transient_input_faults_recover_without_external_events(self):
        self.run_case("recovery")

    def test_smb5_usb_input_is_quiesced_during_probe_and_teardown(self):
        self.run_case("usb-input-lifetime")

    def test_smb5_aicl_failure_is_reported_and_reconciled(self):
        self.run_case("aicl-errors")

    def test_health_snapshot_and_disable_error(self):
        self.run_case("health")

    def test_ov_vectors_temperature_priority_clearing_and_errors(self):
        self.run_case("ov")

    def test_recharge_mode_threshold_samples_and_reserved_bits(self):
        self.run_case("recharge")

    def test_smb2_status_and_fg_inheritance_unchanged(self):
        self.run_case("status-smb2")

    def test_smb5_status_and_fg_inheritance(self):
        self.run_case("status-smb5")

    def test_smb5_pause_reaches_powerd_three_sample_shutdown(self):
        status = run_command([str(self.binary), "pause-status"], check=True, capture_output=True, text=True).stdout.strip()
        powerd = (ROOT.parent / "packaging/lmi-device-support/src/usr/sbin/lmi-powerd").read_text()
        start = powerd.index('  if [ "$bat_status" = "Discharging" ]')
        block = powerd[start:powerd.index("\n  proto=", start)]
        # Execute the production branch, with all external actions replaced by shell stubs.
        script = r'''
set -eu
bat_status=$1
low_volt_count=0
shutdown_calls=0
cap_valid=yes
cap=1
volt=3000000
CRITICAL_SHUTDOWN_VOLT_UV=3200000
CRITICAL_SHUTDOWN_PERCENT=3
emit() { :; }
wall() { :; }
systemctl() { test "$1" = poweroff; shutdown_calls=$((shutdown_calls + 1)); }
poweroff() { exit 99; }
sleep() { test "$1" = 60; }
for sample in 1 2 3; do
''' + block + r'''
done
test "$low_volt_count" -eq 3
test "$shutdown_calls" -eq 1
printf 'pause -> %s -> shutdown requests=%s (stub)\n' "$bat_status" "$shutdown_calls"
'''
        run_command(["bash", "-c", script, "powerd-test", status], check=True)

    def test_console_retains_errors_and_filters_warnings(self):
        config = (ROOT / "lmi/scripts/sm8250-server.config").read_text()
        level = int(re.search(r"^CONFIG_CONSOLE_LOGLEVEL_DEFAULT=(\d+)$", config, re.M)[1])
        # printk suppresses levels >= console_loglevel (ERR=3, WARNING=4).
        self.assertLess(3, level)
        self.assertGreaterEqual(4, level)

    def test_panic_comment_does_not_promise_prev_fallback(self):
        config = (ROOT / "lmi/scripts/sm8250-server.config").read_text()
        policy = config[config.index("# CFG-08 policy:"):
                        config.index("CONFIG_BOOTPARAM_HUNG_TASK_PANIC=1")]
        self.assertNotIn("reboots into\n# the ESP .prev fallback", policy)
        self.assertRegex(policy, r"does not automatically (?:select|switch to) .prev")

    def test_fg_discharge_at_full_soc(self):
        self.run_case("fg")

    def test_first_zero_rtc_offset_both_backends(self):
        self.run_case("rtc")

    def test_probe_safety_order(self):
        self.run_case("probe")
        early_disable = re.search(r'\trc = regmap_update_bits\([^;]+CHARGING_ENABLE_CMD_BIT, 0\);',
                                  self.probe)[0]
        check_protection = '\trc = smb_check_charge_config(chip);\n\tif (rc)'
        init = re.search(r'\trc = smb_init_hw\([^;]+;\n\tif \(rc < 0\)\n\t\treturn rc;\n',
                         self.probe)[0]
        after_publish = '\t/* Only probe consumes battery metadata;'
        for name, mutant, expected in (
            ('initial disable',
             self.probe.replace(early_disable, '\trc = 0;\n\tif (false)\n\t' + early_disable),
             '!(map.regs[CHARGING_ENABLE_CMD] & CHARGING_ENABLE_CMD_BIT)'),
            ('protection error',
             self.probe.replace(check_protection, check_protection + '\n\t\trc = 0;\n\tif (rc)'),
             'rc == -EIO && !probe_on'),
            ('premature publication',
             self.probe.replace(init, '').replace(after_publish, init + '\n' + after_publish),
             'map.writes[WD_CFG] && !(map.regs[WD_CFG] & SMB_WATCHDOG_ENABLE_MASK)'),
        ):
            with self.subTest(name=name):
                self.assertNotEqual(mutant, self.probe)
                source = self.harness.replace(self.probe, mutant)
                self.assertNotEqual(source, self.harness)
                binary = self.compile_harness(Path(self.workspace.name) / "probe-mutant.c", source)
                fixture.run_fixture(binary, "probe", assertion=expected)


class EntryBackendTests(unittest.TestCase):
    def test_rtc_work_releases_wakeup_source_on_read_error(self):
        harness = importlib.import_module('test-rest-fixes')
        source = 'drivers/rtc/interface.c'
        functions = '\n'.join(harness.function(source, name, static=False) for name in (
            'rtc_set_time', 'rtc_update_irq', 'rtc_timer_do_work'))
        harness.run_c(r'''
#include <assert.h>
#include <errno.h>
#include <stdbool.h>
#include <stddef.h>
#define container_of(ptr,type,member) ((type *)((char *)(ptr)-offsetof(type,member)))
#define IS_ERR_OR_NULL(ptr) (!(ptr))
#define trace_rtc_set_time(...) ((void)0)
#define trace_rtc_timer_dequeue(...) ((void)0)
#define trace_rtc_timer_enqueue(...) ((void)0)
#define trace_rtc_timer_fired(...) ((void)0)
#define dev_err(...) ((void)0)
typedef long ktime_t;
struct rtc_time { ktime_t secs; };
struct rtc_wkalrm { struct rtc_time time; bool enabled; };
struct timerqueue_node { ktime_t expires; };
struct rtc_device;
struct rtc_timer {
 struct timerqueue_node node;
 bool enabled;
 void (*func)(struct rtc_device *);
 struct rtc_device *rtc;
 ktime_t period;
};
struct device { struct device *parent; bool awake; };
struct work_struct { bool pending; };
struct rtc_class_ops { int (*set_time)(struct device *,struct rtc_time *); };
struct rtc_device {
 struct device dev;
 bool ops_lock;
 struct work_struct irqwork;
 struct rtc_timer uie_rtctimer;
 const struct rtc_class_ops *ops;
 struct timerqueue_node *timerqueue;
};
static bool fail_read=true;
static int fired, relaxed;
static void mutex_lock(bool *lock) { assert(!*lock); *lock=true; }
static int mutex_lock_interruptible(bool *lock) { mutex_lock(lock); return 0; }
static void mutex_unlock(bool *lock) { assert(*lock); *lock=false; }
static void pm_stay_awake(struct device *dev) { dev->awake=true; }
static void pm_relax(struct device *dev) { assert(dev->awake); dev->awake=false; relaxed++; }
static void schedule_work(struct work_struct *work) { work->pending=true; }
static int rtc_valid_tm(struct rtc_time *tm) { return 0; }
static int rtc_valid_range(struct rtc_device *rtc,struct rtc_time *tm) { return 0; }
static void rtc_subtract_offset(struct rtc_device *rtc,struct rtc_time *tm) { }
static int rtc_update_irq_enable(struct rtc_device *rtc,unsigned int enabled) { assert(false); return -EINVAL; }
static int set_time(struct device *dev,struct rtc_time *tm) { return -EIO; }
static int __rtc_read_time(struct rtc_device *rtc,struct rtc_time *tm)
{ assert(rtc->ops_lock); tm->secs=100; return fail_read ? -ENODATA : 0; }
static ktime_t rtc_tm_to_ktime(struct rtc_time tm) { return tm.secs; }
static struct rtc_time rtc_ktime_to_tm(ktime_t t) { return (struct rtc_time){t}; }
static ktime_t ktime_to_ns(ktime_t t) { return t; }
static ktime_t ktime_add(ktime_t a,ktime_t b) { return a+b; }
static struct timerqueue_node *timerqueue_getnext(struct timerqueue_node **queue) { return *queue; }
static void timerqueue_add(struct timerqueue_node **queue,struct timerqueue_node *node) { *queue=node; }
static void timerqueue_del(struct timerqueue_node **queue,struct timerqueue_node *node)
{ assert(*queue==node); *queue=NULL; }
static int __rtc_set_alarm(struct rtc_device *rtc,struct rtc_wkalrm *alarm) { assert(false); return -EINVAL; }
static void rtc_alarm_disable(struct rtc_device *rtc) { assert(rtc->ops_lock); }
static void timer_fired(struct rtc_device *rtc) { assert(rtc->ops_lock); fired++; }
''' + functions + r'''
static void run_pending_work(struct rtc_device *rtc)
{
 assert(rtc->dev.parent->awake && rtc->irqwork.pending);
 rtc->irqwork.pending=false;
 rtc_timer_do_work(&rtc->irqwork);
 assert(!rtc->dev.parent->awake && !rtc->ops_lock);
}
int main(void)
{
 const struct rtc_class_ops ops={.set_time=set_time};
 struct device parent={0};
 struct rtc_device rtc={.dev={.parent=&parent},.ops=&ops};
 struct rtc_timer timer={.node={50},.enabled=true,.func=timer_fired,.rtc=&rtc};
 struct rtc_time time={100};
 rtc.timerqueue=&timer.node;
 assert(rtc_set_time(&rtc,&time)==-EIO);
 run_pending_work(&rtc);
 assert(relaxed==1 && !fired && timer.enabled && rtc.timerqueue==&timer.node);
 rtc_update_irq(&rtc,1,0);
 run_pending_work(&rtc);
 assert(relaxed==2 && !fired && timer.enabled && rtc.timerqueue==&timer.node);
 fail_read=false;
 rtc_update_irq(&rtc,1,0);
 run_pending_work(&rtc);
 assert(relaxed==3 && fired==1 && !timer.enabled && !rtc.timerqueue);
}
''')

    def test_fg_probe_samples_and_notifications(self):
        source = (ROOT / "drivers/power/supply/qcom_fg.c").read_text()
        defines = '\n'.join(line for line in source.splitlines() if line.startswith('#define ')) + '\n'
        chip = declaration(source, 'struct qcom_fg_chip {')
        props = source[source.index('static enum power_supply_property qcom_fg_props[]'):source.index('\n};', source.index('static enum power_supply_property qcom_fg_props[]')) + 3]
        desc = declaration(source, 'static const struct power_supply_desc qcom_fg_psy_desc =')
        functions = '\n'.join(function(source, n) for n in (
            'qcom_fg_read', 'qcom_fg_read_snapshot', 'qcom_fg_get_capacity', 'qcom_fg_get_temperature',
            'qcom_fg_get_current', 'qcom_fg_get_voltage', 'qcom_fg_get_property',
            'qcom_fg_handle_battery_change', 'qcom_fg_status_changed_work',
            'qcom_fg_notifier_call', 'qcom_fg_unregister_notifier'))
        if 'static int qcom_fg_link_charger(' in source:
            functions += '\n' + function(source, 'qcom_fg_link_charger')
        probe = function(source, 'qcom_fg_probe')
        shim = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stddef.h>
#include <stdlib.h>
#include <string.h>
#include <stdio.h>
#include <errno.h>
typedef uint8_t u8; typedef uint16_t u16; typedef int16_t s16;
typedef uint64_t u64; typedef int64_t s64;
#define ARRAY_SIZE(a) (sizeof(a)/sizeof((a)[0]))
#define BIT(n) (1U << (n))
#define DIV_ROUND_CLOSEST(n,d) (((n)+(d)/2)/(d))
#define min(a,b) ((a)<(b)?(a):(b))
#define div_s64(a,b) ((a)/(b))
#define div_u64(a,b) ((a)/(b))
#define READ_ONCE(x) (x)
#define WRITE_ONCE(x,v) ((x)=(v))
#define container_of(p,t,m) ((t *)((char *)(p)-offsetof(t,m)))
#define to_delayed_work(p) container_of(p,struct delayed_work,work)
#define msecs_to_jiffies(x) (x)
#define GFP_KERNEL 0
#define IRQ_HANDLED 1
#define IRQF_ONESHOT 1
#define PSY_EVENT_PROP_CHANGED 1
#define NOTIFY_OK 0
#define EPROBE_DEFER 517
#define IS_ERR(p) ((uintptr_t)(p)>=(uintptr_t)-4095)
#define PTR_ERR(p) ((int)(intptr_t)(p))
#define ERR_PTR(e) ((void *)(intptr_t)(e))
#define dev_err(...) ((void)0)
#define dev_warn_once(...) ((void)0)
#define dev_err_probe(d,e,...) (e)
typedef int irqreturn_t;
enum power_supply_property { POWER_SUPPLY_PROP_STATUS, POWER_SUPPLY_PROP_TECHNOLOGY,
 POWER_SUPPLY_PROP_CAPACITY, POWER_SUPPLY_PROP_CURRENT_NOW, POWER_SUPPLY_PROP_VOLTAGE_NOW,
 POWER_SUPPLY_PROP_PRESENT, POWER_SUPPLY_PROP_TEMP };
enum { POWER_SUPPLY_STATUS_UNKNOWN, POWER_SUPPLY_STATUS_DISCHARGING,
 POWER_SUPPLY_STATUS_CHARGING, POWER_SUPPLY_STATUS_FULL, POWER_SUPPLY_STATUS_NOT_CHARGING,
 POWER_SUPPLY_TECHNOLOGY_LION, POWER_SUPPLY_TYPE_BATTERY };
union power_supply_propval { int intval; };
enum { DL_DEV_PROBING, DL_DEV_DRIVER_BOUND, DL_DEV_UNBINDING };
enum { DL_STATE_CONSUMER_PROBE, DL_STATE_SUPPLIER_UNBIND };
#define DL_FLAG_AUTOREMOVE_CONSUMER 1
struct fwnode_handle { int unused; };
struct device { struct device *parent; struct { int status; } links; };
struct device_link { int status; };
struct platform_device { struct device dev; };
struct regmap { int unused; };
struct work_struct { void (*fn)(struct work_struct *); };
struct delayed_work { struct work_struct work; bool pending; };
struct notifier_block { int (*notifier_call)(struct notifier_block *,unsigned long,void *); };
struct power_supply { void *data; };
struct power_supply_config { void *drv_data, *fwnode; };
struct power_supply_desc { const char *name; int type;
 enum power_supply_property *properties; size_t num_properties;
 int (*get_property)(struct power_supply *,enum power_supply_property,union power_supply_propval *); };
static struct power_supply battery, charger;
static struct device supplier={.links={DL_DEV_DRIVER_BOUND}};
static struct device_link link;
static bool linked, unbind_on_link;
static int reference_count, platform_bus_type;
static struct notifier_block *registered_nb;
static struct delayed_work *queued;
static void (*cleanup)(void *); static void *cleanup_data, *allocated;
static int changes, reads, read_error, supplier_error, registrations;
static int missing_irq_number=8;
static unsigned last_reg; static u8 registers[0x1000];
static irqreturn_t (*soc_irq)(int,void *), (*missing_irq)(int,void *); static void *irq_data;
static void *system_percpu_wq;
static void *devm_kzalloc(struct device *d,size_t size,int flags) { return allocated=calloc(1,size); }
static struct regmap *dev_get_regmap(struct device *d,void *unused) { return (void *)1; }
static int device_property_read_u32(struct device *d,const char *name,unsigned *v) { *v=0x100; return 0; }
static bool device_property_present(struct device *d,const char *name) { return true; }
static struct power_supply *devm_power_supply_get_by_reference(struct device *d,const char *name)
{
 assert(linked && supplier.links.status==DL_DEV_DRIVER_BOUND);
 if (supplier_error) return ERR_PTR(supplier_error);
 reference_count++;
 return &charger;
}
static void *dev_fwnode(struct device *d) { return d; }
static struct fwnode_handle *fwnode_find_reference(void *node,const char *name,int index)
{ static struct fwnode_handle fwnode; assert(!strcmp(name,"power-supplies") && !index); return &fwnode; }
static void __free_fwnode_handle(struct fwnode_handle **node) { assert(*node); }
static void __free_put_device(struct device **dev) { assert(!*dev || *dev==&supplier); }
#define __free(name) __attribute__((cleanup(__free_##name)))
static struct device *bus_find_device_by_fwnode(int *bus,struct fwnode_handle *node)
{ assert(bus==&platform_bus_type && node); return &supplier; }
static struct device_link *device_link_add(struct device *consumer,struct device *provider,int flags)
{
 assert(provider==&supplier && flags==DL_FLAG_AUTOREMOVE_CONSUMER);
 linked=true;
 if (unbind_on_link) supplier.links.status=DL_DEV_UNBINDING;
 link.status=unbind_on_link ? DL_STATE_SUPPLIER_UNBIND : DL_STATE_CONSUMER_PROBE;
 return &link;
}
static struct power_supply *devm_power_supply_register(struct device *d,const struct power_supply_desc *desc,const struct power_supply_config *cfg)
{ registrations++; battery.data=cfg->drv_data; return &battery; }
static int platform_get_irq_byname(struct platform_device *d,const char *name) { return 7; }
static int platform_get_irq_byname_optional(struct platform_device *d,const char *name)
{ assert(!strcmp(name,"batt-missing")); return missing_irq_number; }
static int devm_request_threaded_irq(struct device *d,int irq,void *top,irqreturn_t (*fn)(int,void *),int flags,const char *name,void *data)
{
 if (irq==7) { assert(!strcmp(name,"soc-delta")); soc_irq=fn; }
 else { assert(irq==8 && !strcmp(name,"batt-missing")); missing_irq=fn; }
 irq_data=data; return 0;
}
#define INIT_DELAYED_WORK(w,f) do { (w)->work.fn=(f); } while(0)
static int power_supply_reg_notifier(struct notifier_block *n) { assert(n->notifier_call); registered_nb=n; return 0; }
static void power_supply_unreg_notifier(struct notifier_block *n) { assert(n==registered_nb); registered_nb=NULL; }
static void cancel_delayed_work_sync(struct delayed_work *w) { assert(!registered_nb); w->pending=false; }
static int devm_add_action_or_reset(struct device *d,void (*fn)(void *),void *data) { cleanup=fn; cleanup_data=data; return 0; }
static void *power_supply_get_drvdata(struct power_supply *p) { return p->data; }
static int power_supply_get_property(struct power_supply *p,enum power_supply_property prop,union power_supply_propval *v) { return -ENODEV; }
static int regmap_bulk_read(struct regmap *m,unsigned reg,void *out,int len)
{ reads++; last_reg=reg; if(read_error) return read_error; memcpy(out,registers+reg,len); return 0; }
static void power_supply_changed(struct power_supply *p) { assert(p==&battery); changes++; }
static void mod_delayed_work(void *wq,struct delayed_work *work,unsigned delay)
{ assert(delay==1000 && work->work.fn); queued=work; work->pending=true; }
'''
        main = r'''
static void unbind_supplier(void)
{
 assert(linked);
 if (registered_nb) cleanup(cleanup_data);
 assert(!registered_nb && (!queued || !queued->pending));
 if (reference_count) {
     assert(reference_count==1 && battery.data);
     battery.data=NULL;
     reference_count--;
 }
 assert(!reference_count);
 linked=false;
 free(allocated);
}
int main(void) {
 struct platform_device pdev={0}; union power_supply_propval value;
 supplier.links.status=DL_DEV_PROBING;
 assert(qcom_fg_probe(&pdev)==-EPROBE_DEFER && !registrations && !reference_count); free(allocated);
 supplier.links.status=DL_DEV_DRIVER_BOUND;
 unbind_on_link=true;
 assert(qcom_fg_probe(&pdev)==-EPROBE_DEFER && !registrations && !reference_count);
 unbind_supplier();
 unbind_on_link=false; supplier.links.status=DL_DEV_DRIVER_BOUND;
 supplier_error=-EPROBE_DEFER;
 assert(qcom_fg_probe(&pdev)==-EPROBE_DEFER && !registrations); unbind_supplier();
 supplier_error=0; assert(!qcom_fg_probe(&pdev));
 assert(registrations==1 && registered_nb && soc_irq && cleanup);
 assert(qcom_fg_psy_desc.get_property);
 registers[0x109]=registers[0x10a]=255;
 assert(!qcom_fg_psy_desc.get_property(&battery,POWER_SUPPLY_PROP_CAPACITY,&value));
 assert(value.intval==100 && last_reg==0x10a && reads);
 registers[0x2a2]=0xfe; registers[0x2a3]=0xff;
 registers[0x2a8]=0xfe; registers[0x2a9]=0xff;
 assert(!qcom_fg_psy_desc.get_property(&battery,POWER_SUPPLY_PROP_CURRENT_NOW,&value));
 assert(value.intval==976 && last_reg==0x2a8);
 registers[0x2a0]=0x00; registers[0x2a1]=0x80;
 registers[0x2a6]=0x00; registers[0x2a7]=0x80;
 assert(!qcom_fg_psy_desc.get_property(&battery,POWER_SUPPLY_PROP_VOLTAGE_NOW,&value));
 assert(value.intval==3999989 && last_reg==0x2a6);
 unsigned before=reads;
 registers[0x10a]=254;
 assert(qcom_fg_psy_desc.get_property(&battery,POWER_SUPPLY_PROP_CAPACITY,&value)==-EAGAIN);
 assert(reads-before==2*FG_READ_RETRIES);
 registers[0x10a]=255;
 before=reads; registers[0x2a8]=0;
 assert(qcom_fg_psy_desc.get_property(&battery,POWER_SUPPLY_PROP_CURRENT_NOW,&value)==-EAGAIN);
 assert(reads-before==2*FG_READ_RETRIES);
 registers[0x2a8]=0xfe;
 read_error=-EIO;
 assert(qcom_fg_psy_desc.get_property(&battery,POWER_SUPPLY_PROP_CAPACITY,&value)==-EIO);
 read_error=0;
 assert(registered_nb->notifier_call(registered_nb,PSY_EVENT_PROP_CHANGED,&battery)==NOTIFY_OK && !changes);
 assert(registered_nb->notifier_call(registered_nb,PSY_EVENT_PROP_CHANGED,&charger)==NOTIFY_OK);
 assert(changes==1 && queued && queued->pending);
 queued->work.fn(&queued->work); assert(changes==2);
 assert(soc_irq(7,irq_data)==IRQ_HANDLED && changes==3);
 assert(!qcom_fg_psy_desc.get_property(&battery,POWER_SUPPLY_PROP_PRESENT,&value));
 assert(value.intval==1 && last_reg==0x310);
 registers[0x310]=1;
 assert(missing_irq && missing_irq(8,irq_data)==IRQ_HANDLED && changes==4);
 assert(!qcom_fg_psy_desc.get_property(&battery,POWER_SUPPLY_PROP_PRESENT,&value));
 assert(value.intval==0);
 read_error=-EIO;
 assert(qcom_fg_psy_desc.get_property(&battery,POWER_SUPPLY_PROP_PRESENT,&value)==-EIO);
 read_error=0; registers[0x310]=0;
 assert(missing_irq(8,irq_data)==IRQ_HANDLED && changes==5);
 assert(!qcom_fg_psy_desc.get_property(&battery,POWER_SUPPLY_PROP_PRESENT,&value) && value.intval==1);
 assert(reference_count==1);
 unbind_supplier(); queued=NULL;
 missing_irq=NULL; missing_irq_number=-ENXIO;
 assert(!qcom_fg_probe(&pdev) && !missing_irq);
 assert(!qcom_fg_psy_desc.get_property(&battery,POWER_SUPPLY_PROP_PRESENT,&value) && value.intval==1);
 unbind_supplier();
 missing_irq_number=-EPROBE_DEFER;
 assert(qcom_fg_probe(&pdev)==-EPROBE_DEFER && !registered_nb); unbind_supplier();
 puts("FG full probe -> property table -> real samples/IRQ/notifier/work -> devres PASS");
}
'''
        # Functions refer to the real chip; the actual property table and probe
        # supply their consumers rather than rebuilding those registrations.
        body = shim + defines + chip + props + functions + desc + probe + main
        runner = importlib.import_module('test-rest-fixes').run_c
        runner(body)
        for label, call, replacement in (
            ('callback', 'chip->nb.notifier_call = qcom_fg_notifier_call;',
             'chip->nb.notifier_call = NULL;'),
            ('registration', 'ret = power_supply_reg_notifier(&chip->nb);',
             'ret = 0; /* notifier registration removed */'),
        ):
            self.assertEqual(probe.count(call), 1)
            mutant = probe.replace(call, replacement)
            with self.assertRaises(subprocess.CalledProcessError):
                runner(shim + defines + chip + props + functions + desc + mutant + main)
            print(f'FG production notifier {label} deletion: rejected')


    def test_rtc_probe_real_efi_nvmem_backends(self):
        source = (ROOT / 'drivers/rtc/rtc-pm8xxx.c').read_text()
        lock = (function(source, 'pm8xxx_rtc_lock_uefi_write')
                if 'static int pm8xxx_rtc_lock_uefi_write(' in source else '')
        functions = lock + '\n' + '\n'.join(function(source, n) for n in (
            'pm8xxx_rtc_read_uefi_offset', 'pm8xxx_rtc_write_uefi_offset',
            'pm8xxx_rtc_read_nvmem_offset', 'pm8xxx_rtc_write_nvmem_offset',
            'pm8xxx_rtc_probe_offset', 'pm8xxx_rtc_write_offset', 'pm8xxx_rtc_update_offset'))
        functions += '\n' + '\n'.join(function(source, n) for n in (
            'pm8xxx_rtc_set_time', 'pm8xxx_rtc_read_time',
            'pm8xxx_rtc_set_alarm', 'pm8xxx_rtc_read_alarm'))
        probe = function(source, 'pm8xxx_rtc_probe')
        shim = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stddef.h>
#include <stdlib.h>
#include <string.h>
#include <stdio.h>
#include <errno.h>
typedef uint8_t u8; typedef uint32_t u32; typedef uint32_t __le32;
typedef int32_t s32;
typedef unsigned long efi_status_t;
#define CONFIG_EFI 1
#define IS_ENABLED(x) (x)
#define __packed __attribute__((packed))
#define IS_ERR(p) ((uintptr_t)(p)>=(uintptr_t)-4095)
#define PTR_ERR(p) ((int)(intptr_t)(p))
#define ERR_PTR(e) ((void *)(intptr_t)(e))
#define EPROBE_DEFER 517
#define EFI_SUCCESS 0
#define RTC_TIMESTAMP_EPOCH_GPS 315964800
#define QCOM_UEFI_NAME L"RTCInfo"
#define QCOM_UEFI_ATTRS 7
#define cpu_to_le32(x) (x)
#define le32_to_cpu(x) (x)
#define GFP_KERNEL 0
#define U32_MAX UINT32_MAX
#define IRQF_TRIGGER_RISING 1
#define RTC_FEATURE_ALARM 1
#define NUM_8_BIT_RTC_REGS 4
#define PM8xxx_RTC_ALARM_ENABLE 0x80
#define dev_dbg(...) ((void)0)
#define dev_warn(...) ((void)0)
#define kfree free
struct device { struct device *parent; void *of_node, *data; };
struct platform_device { struct device dev; };
struct rtc_device { void *ops; unsigned long range_max, features[1]; };
struct rtc_time { u32 secs; };
struct rtc_wkalrm { struct rtc_time time; bool enabled; };
struct of_device_id { const void *data; };
struct pm8xxx_rtc_regs { unsigned alarm_rw, alarm_ctrl, alarm_en; };
struct qcom_uefi_rtc_info { __le32 offset_gps; u8 reserved[8]; } __packed;
struct pm8xxx_rtc { struct rtc_device *rtc; void *regmap; bool allow_set_time,use_uefi;
 int alarm_irq; const struct pm8xxx_rtc_regs *regs; struct device *dev; struct qcom_uefi_rtc_info rtc_info;
 void *nvmem_cell; u32 offset; bool has_offset; u8 rtc_info_reserved[8]; };
static int QCOM_UEFI_GUID, pm8xxx_rtc_ops;
static const struct pm8xxx_rtc_regs alarm_regs = { 0x10, 0x20, PM8xxx_RTC_ALARM_ENABLE };
static const struct of_device_id pm8xxx_id_table[1]={{&alarm_regs}};
static int nvmem_error=-ENOENT, efi_error, lock_error, read_error, write_error;
static bool request_efi=true, allow_set_time, efi_available=true, locked;
static bool efi_writable=true;
static size_t nvmem_size=4; static unsigned long efi_size=12;
static u32 saved=100, raw=1000; static unsigned reads,writes,registered;
static u8 reserved[8] = {1, 3, 5, 7, 9, 11, 13, 15};
static u32 alarm_raw; static unsigned alarm_ctrl;
static struct pm8xxx_rtc *instance;
static void *devm_nvmem_cell_get(struct device *d,const char *name) { return nvmem_error ? ERR_PTR(nvmem_error) : (void *)1; }
static void *nvmem_cell_read(void *cell,size_t *len)
{ if(read_error)return ERR_PTR(read_error); *len=nvmem_size; void *p=malloc(4); memcpy(p,&saved,4); reads++; return p; }
static int nvmem_cell_write(void *cell,void *buf,size_t size)
{ assert(size==4); if(write_error)return write_error; memcpy(&saved,buf,4); writes++; return 0; }
static u32 get_unaligned_le32(const void *p) { u32 v; memcpy(&v,p,4); return v; }
static void put_unaligned_le32(u32 v,void *p) { memcpy(p,&v,4); }
static int efivar_lock(void) { if(lock_error)return lock_error; assert(!locked); locked=true; return 0; }
static void efivar_unlock(void) { assert(locked); locked=false; }
static efi_status_t efivar_get_variable(const void *name,void *guid,void *attrs,unsigned long *size,void *data)
{
    assert(locked); *size=efi_size; reads++;
    if (efi_error) return efi_error;
    struct qcom_uefi_rtc_info *info = data;
    info->offset_gps=saved;
    memcpy(info->reserved,reserved,sizeof(reserved));
    return 0;
}
static bool efivar_supports_writes(void) { assert(locked); return efi_writable; }
static efi_status_t efivar_set_variable_locked(const void *name,void *guid,unsigned attrs,unsigned long size,void *data,bool nonblocking)
{
    assert(locked && !nonblocking);
    if (write_error) return 1;
    assert(size==12 && attrs==7);
    struct qcom_uefi_rtc_info *info = data;
    assert(!memcmp(info->reserved,reserved,sizeof(reserved)));
    saved=info->offset_gps; writes++; return 0;
}
static int efi_status_to_err(efi_status_t status) { return status == 2 ? -ENOENT : status ? -EIO : 0; }
static bool efivar_is_available(void) { return efi_available; }
static bool of_property_read_bool(void *node,const char *name)
{ return !strcmp(name,"allow-set-time") ? allow_set_time : request_efi; }
static const struct of_device_id *of_match_node(const void *table,void *node) { return pm8xxx_id_table; }
static void *devm_kzalloc(struct device *d,size_t size,int flags) { return instance=calloc(1,size); }
static void *dev_get_regmap(struct device *d,void *name) { return (void *)1; }
static int platform_get_irq(struct platform_device *p,int i) { return 7; }
static int pm8xxx_rtc_enable(struct pm8xxx_rtc *r) { return 0; }
static void platform_set_drvdata(struct platform_device *p,void *data) { p->dev.data=data; }
static struct rtc_device *devm_rtc_allocate_device(struct device *d) { static struct rtc_device rtc; memset(&rtc,0,sizeof(rtc)); return &rtc; }
static int pm8xxx_alarm_trigger(int irq,void *data) { return 0; }
static int devm_request_any_context_irq(struct device *d,int irq,int (*fn)(int,void *),int flags,const char *name,void *data) { return 0; }
static int devm_pm_set_wake_irq(struct device *d,int irq) { return 0; }
static void devm_device_init_wakeup(struct device *d) { }
static void clear_bit(int n,unsigned long *bits) { *bits &= ~(1UL<<n); }
static int devm_rtc_register_device(struct rtc_device *r) { assert(r->ops==&pm8xxx_rtc_ops && r->range_max==U32_MAX); registered++; return 0; }
static int pm8xxx_rtc_read_raw(struct pm8xxx_rtc *r,u32 *v) { *v=raw; return 0; }
static int __pm8xxx_rtc_set_time(struct pm8xxx_rtc *r,u32 v) { assert(r->allow_set_time); raw=v; return 0; }
static void *dev_get_drvdata(struct device *d) { return d->data; }
static u32 rtc_tm_to_time64(struct rtc_time *tm) { return tm->secs; }
static void rtc_time64_to_tm(u32 secs, struct rtc_time *tm) { tm->secs=secs; }
static int regmap_update_bits(void *map,unsigned reg,unsigned mask,unsigned val)
{ assert(reg==alarm_regs.alarm_ctrl); alarm_ctrl=(alarm_ctrl & ~mask) | val; return 0; }
static int regmap_bulk_write(void *map,unsigned reg,void *buf,size_t size)
{ assert(reg==alarm_regs.alarm_rw && size==4); alarm_raw=get_unaligned_le32(buf); return 0; }
static int regmap_bulk_read(void *map,unsigned reg,void *buf,size_t size)
{ assert(reg==alarm_regs.alarm_rw && size==4); put_unaligned_le32(alarm_raw,buf); return 0; }
static int regmap_read(void *map,unsigned reg,unsigned *val)
{ assert(reg==alarm_regs.alarm_ctrl); *val=alarm_ctrl; return 0; }
'''
        main = r'''
int main(void) {
 struct platform_device p={0};
 assert(!pm8xxx_rtc_probe(&p)); struct pm8xxx_rtc *r=instance;
 assert(registered==1 && r->use_uefi && r->has_offset && !r->nvmem_cell && reads==1);
 assert(r->offset==315964900 && !locked);
 assert(!pm8xxx_rtc_update_offset(r,raw+315965000));
 assert(writes==1 && saved==200 && r->offset==315965000);
 write_error=-EIO; u32 previous=r->offset;
 assert(pm8xxx_rtc_update_offset(r,raw+previous+100)==-EIO && r->offset==previous);
 write_error=0; free(r);
 efi_writable=false; unsigned before=registered;
 assert(!pm8xxx_rtc_probe(&p) && registered==before+1 && !locked);
 r=instance;
 struct rtc_time tm;
 assert(!pm8xxx_rtc_read_time(&p.dev,&tm) && tm.secs==raw+315965000);
 struct rtc_wkalrm alarm={.time={tm.secs+60},.enabled=true};
 assert(!pm8xxx_rtc_set_alarm(&p.dev,&alarm) && alarm_raw==raw+60);
 memset(&alarm,0,sizeof(alarm));
 assert(!pm8xxx_rtc_read_alarm(&p.dev,&alarm) && alarm.enabled && alarm.time.secs==tm.secs+60);
 unsigned old_writes=writes;
 assert(pm8xxx_rtc_set_time(&p.dev,&tm)==-EROFS && writes==old_writes && !locked);
 tm.secs++;
 assert(pm8xxx_rtc_set_time(&p.dev,&tm)==-EROFS && r->offset==315965000);
 tm.secs+=30;
 assert(pm8xxx_rtc_set_time(&p.dev,&tm)==-EROFS && writes==old_writes && !locked);
 free(r);
 efi_error=2;
 assert(!pm8xxx_rtc_probe(&p) && registered==before+2);
 assert(pm8xxx_rtc_read_time(&p.dev,&tm)==-ENODATA);
 assert(pm8xxx_rtc_set_alarm(&p.dev,&alarm)==-ENODATA);
 assert(pm8xxx_rtc_set_time(&p.dev,&tm)==-EROFS && !instance->has_offset && !locked);
 efi_writable=true;
 memset(reserved,0,sizeof(reserved));
 tm.secs=raw;
 assert(!pm8xxx_rtc_set_time(&p.dev,&tm) && instance->has_offset && instance->offset==0);
 assert(saved==(u32)-RTC_TIMESTAMP_EPOCH_GPS && writes==old_writes+1 && !locked);
 free(instance);
 efi_error=0;
 efi_writable=true;
 nvmem_error=0; reads=writes=0; saved=123;
 assert(!pm8xxx_rtc_probe(&p)); r=instance;
 assert(r->nvmem_cell && r->has_offset && r->offset==123 && reads==1 && !r->use_uefi);
 assert(!pm8xxx_rtc_update_offset(r,raw+223) && saved==223 && writes==1);
 nvmem_size=3; assert(pm8xxx_rtc_read_nvmem_offset(r)==-EINVAL);
 free(r);
 nvmem_error=-EPROBE_DEFER; before=registered;
 assert(pm8xxx_rtc_probe(&p)==-EPROBE_DEFER && registered==before); free(instance);
 nvmem_error=-ENOENT; efi_error=1;
 assert(pm8xxx_rtc_probe(&p)==-EIO && registered==before); free(instance);
 request_efi=false;
 assert(!pm8xxx_rtc_probe(&p));
 assert(!pm8xxx_rtc_read_time(&p.dev,&tm) && tm.secs==raw);
 assert(pm8xxx_rtc_set_time(&p.dev,&tm)==-ENODEV);
 free(instance);
 request_efi=allow_set_time=true;
 assert(!pm8xxx_rtc_probe(&p));
 tm.secs=raw+1;
 assert(!pm8xxx_rtc_set_time(&p.dev,&tm) && raw==tm.secs);
 free(instance);
 puts("RTC full probe -> real EFI/nvmem read/write + error propagation PASS");
}
'''
        runner = importlib.import_module('test-rest-fixes').run_c
        runner(shim + functions + probe + main)
        call = 'rc = pm8xxx_rtc_probe_offset(rtc_dd);'
        self.assertEqual(probe.count(call), 1)
        mutant = probe.replace(call, 'rc = 0; /* backend entry removed */')
        with self.assertRaises(subprocess.CalledProcessError):
            runner(shim + functions + mutant + main)
        print('RTC production probe-to-backend deletion: rejected')


if __name__ == "__main__":
    unittest.main(verbosity=2)
