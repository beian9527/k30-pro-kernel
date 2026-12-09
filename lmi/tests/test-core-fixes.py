#!/usr/bin/env python3
"""Inject transport and supplier failures into the actual core driver functions.

Native stubs check resource ownership, lock order and bounded retry decisions.
These offline checks do not replace DRM/DSI/PLL hardware fault injection.
"""
from pathlib import Path
import re
import shutil
import importlib
import tempfile
import unittest

fixture = importlib.import_module("test-rest-fixes")
run_command = fixture.run_command

ROOT = Path(__file__).resolve().parents[2]


def function(path, name, linkage="static "):
    source = (ROOT / path).read_text()
    match = re.search(r"^" + linkage + (r"[\w *\t\n]+?" if linkage == "static " else "") + r"\b" + re.escape(name) +
                      r"\([^;{}]*\)\s*\{", source, re.M)
    if not match:
        raise ValueError(f"production function definition missing: {path}:{name}")
    start = match.start()
    opening = source.index("{", start)
    depth, end = 1, opening + 1
    while depth:
        depth += (source[end] == "{") - (source[end] == "}")
        end += 1
    return source[start:end]



def recovery_transaction(check=None, affected=None):
    """Run the upstream userspace modeset check and real affected-plane walk.

    The panel now only emits a uevent. This verifies the normal KMS owner's
    transaction, not automatic recovery in a server without a modeset client.
    """
    if check is None:
        check = function("drivers/gpu/drm/drm_atomic_helper.c",
                         "drm_atomic_helper_check_modeset", linkage="int\n")
    if affected is None:
        affected = function("drivers/gpu/drm/drm_atomic.c",
                            "drm_atomic_add_affected_planes", linkage="int\n")
    return MODESET + affected + check + MODESET_TEST


COMMON = r'''
#include <assert.h>
#include <errno.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
typedef uint8_t u8;
typedef uint16_t u16;
#define BIT(n) (1UL << (n))
#define container_of(p,t,m) ((t *)((char *)(p) - offsetof(t,m)))
#define dev_err(...) ((void)0)
#define dev_warn(...) ((void)0)
#define dev_dbg(...) ((void)0)
#define bt_dev_err(...) ((void)0)
#define bt_dev_dbg(...) ((void)0)
struct mutex { bool held; };
static void mutex_lock(struct mutex *m) { assert(!m->held); m->held = true; }
static void mutex_unlock(struct mutex *m) { assert(m->held); m->held = false; }
'''

PANEL = r'''
#undef dev_err
static int panel_errors;
#define dev_err(...) ((void)panel_errors++)
#define AMS667UU01_NUM_SUPPLIES 2
#define AMS667UU01_ESD_MAX_RECOVERIES 3
#define AMS667UU01_ESD_ARM_DELAY 1000
#define AMS667UU01_ESD_ARM_RETRY_DELAY 1000
#define DRM_MODE_LINK_STATUS_BAD 1
#define DRM_MODE_LINK_STATUS_GOOD 0
struct regulator { int refs, fail_enable, fail_disable, enables, disables, fail_disable_once; };
struct regulator_bulk_data { struct regulator *consumer; const char *supply; };
static int regulator_enable(struct regulator *r) {
    r->enables++; if (r->fail_enable) return -EIO; r->refs++; return 0;
}
static int regulator_disable(struct regulator *r) {
    r->disables++; if (r->fail_disable) return -EIO;
    if (r->fail_disable_once) { r->fail_disable_once--; return -EIO; }
    assert(r->refs > 0); r->refs--; return 0;
}
struct gpio_desc { int value; };
struct work_struct { int unused; };
struct delayed_work { struct work_struct work; bool queued; };
#define to_delayed_work(p) container_of(p, struct delayed_work, work)
struct drm_crtc_state { bool active; };
struct drm_crtc { struct drm_crtc_state *state; };
struct drm_connector_state { struct drm_crtc *crtc; int link_status; };
struct drm_modeset_lock { struct mutex mutex; };
struct drm_device { struct { struct drm_modeset_lock connection_mutex; } mode_config; };
struct drm_connector { struct drm_connector_state *state; struct drm_device *dev; };
struct drm_atomic_commit { int unused; };
struct drm_panel;
struct drm_panel_funcs {
    int (*prepare)(struct drm_panel *), (*unprepare)(struct drm_panel *);
    int (*enable)(struct drm_panel *), (*disable)(struct drm_panel *);
};
struct drm_panel {
    const struct drm_panel_funcs *funcs;
    struct mutex follower_lock;
    bool prepared, enabled;
    void *backlight;
};
struct mipi_dsi_device { int dev; void *ctx; };
struct ams667uu01 {
    struct drm_panel panel; struct mipi_dsi_device *dsi;
    struct regulator_bulk_data *supplies; struct gpio_desc *reset_gpio;
    struct mutex lock;
    bool powered, enabled, stopping, recovery_requested, esd_armed, monitoring, display_requested;
    unsigned long supplies_enabled, supplies_unknown;
    int supplies_error, last_error, esd_irq;
    void *esd_gpio;
    unsigned int esd_recoveries, esd_arm_retries;
    u16 brightness;
    struct delayed_work esd_recover_work, esd_arm_work;
    struct drm_connector *connector;
};
static struct ams667uu01 *current;
static int init_error, off_error, reset_count, brightness_error, on_calls;
static u16 applied_brightness;
static unsigned int recover_queued, arm_queued, last_delay, notifications;
static int gpio_value = 1, trylocks;
static void *system_dfl_wq;
static struct ams667uu01 *to_ams667uu01(struct drm_panel *p) {
    return container_of(p, struct ams667uu01, panel);
}
static void usleep_range(int a, int b) { }
static void gpiod_set_value_cansleep(struct gpio_desc *g, int value) {
    assert(g); g->value = value; reset_count += value;
}
static int ams667uu01_on(struct ams667uu01 *c, u16 b) {
    assert(!c->reset_gpio->value); on_calls++; return init_error;
}
static int ams667uu01_off(struct ams667uu01 *c) { return off_error; }
static int ams667uu01_write_brightness(struct ams667uu01 *c, u16 b) {
    if (!brightness_error)
        applied_brightness = b;
    return brightness_error;
}
static void disable_irq_nosync(int irq) { }
static void synchronize_irq(int irq) { }
static int gpiod_get_value_cansleep(void *g) { return gpio_value; }
static void mod_delayed_work(void *q, struct delayed_work *w, unsigned int d) {
    w->queued = true;
    if (w == &current->esd_recover_work) { recover_queued++; last_delay = d; }
    else { assert(w == &current->esd_arm_work); arm_queued++; }
}
static void cancel_delayed_work_sync(struct delayed_work *w) { w->queued = false; }
static bool ww_mutex_trylock(struct mutex *m, void *a) {
    assert(!current->lock.held); trylocks++;
    if (m->held) return false;
    mutex_lock(m); return true;
}
static void drm_modeset_unlock(struct drm_modeset_lock *m) { mutex_unlock(&m->mutex); }
static bool msm_kms_queue_panel_recovery(struct drm_connector *c) { return false; }
static void msm_kms_cancel_panel_recovery(struct drm_connector *c, bool sync)
{
    assert(current->lock.held != sync);
}
static void drm_connector_get(struct drm_connector *c) { assert(c); }
static void drm_connector_put(struct drm_connector *c) { assert(c); }
static void drm_sysfs_connector_hotplug_event(struct drm_connector *c) {
    assert(!current->lock.held && !c->dev->mode_config.connection_mutex.mutex.held);
    assert(c->state->link_status == DRM_MODE_LINK_STATUS_BAD); notifications++;
}
struct backlight_device { struct mipi_dsi_device *dsi; u16 brightness; };
static void *bl_get_data(struct backlight_device *b) { return b->dsi; }
static void *mipi_dsi_get_drvdata(struct mipi_dsi_device *d) { return d->ctx; }
static u16 backlight_get_brightness(struct backlight_device *b) { return b->brightness; }
'''

PANEL_CORE = r'''
#define dev_info(...) ((void)0)
#define DRM_DEV_INFO(...) ((void)0)
#define list_for_each_entry(pos, head, member) for (pos = NULL; pos; pos = NULL)
struct drm_panel_follower;
struct drm_panel_follower_funcs {
    int (*panel_prepared)(struct drm_panel_follower *);
    int (*panel_unpreparing)(struct drm_panel_follower *);
    int (*panel_enabled)(struct drm_panel_follower *);
    int (*panel_disabling)(struct drm_panel_follower *);
};
struct drm_panel_follower { const struct drm_panel_follower_funcs *funcs; };
static int backlight_enable(void *bl) { assert(!bl); return 0; }
static int backlight_disable(void *bl) { assert(!bl); return 0; }
static int prepare_result, enable_result, unprepare_result;
static int observe_prepare(struct drm_panel *p) { return prepare_result = ams667uu01_prepare(p); }
static int observe_enable(struct drm_panel *p) { return enable_result = ams667uu01_enable(p); }
static int observe_unprepare(struct drm_panel *p) { return unprepare_result = ams667uu01_unprepare(p); }
static const struct drm_panel_funcs panel_funcs = {
    .prepare = observe_prepare, .enable = observe_enable,
    .disable = ams667uu01_disable, .unprepare = observe_unprepare,
};
'''

PANEL_LIFECYCLE_TEST = r'''
int main(void) {
    struct regulator rails[2] = {0};
    struct regulator_bulk_data supplies[2] = {{&rails[0], "vddio"}, {&rails[1], "vci"}};
    struct gpio_desc reset = {1}; struct mipi_dsi_device dsi = {0};
    struct ams667uu01 ctx = {.panel = {.funcs = &panel_funcs}, .dsi = &dsi,
                            .supplies = supplies, .reset_gpio = &reset};
    struct backlight_device bl = {&dsi, 1200}; int rail = FAULT_RAIL;
    current = &ctx; dsi.ctx = &ctx;
    drm_panel_prepare(&ctx.panel); drm_panel_enable(&ctx.panel);
    assert(ctx.panel.prepared && ctx.panel.enabled && ctx.powered && ctx.enabled);
    assert(!reset.value && !ctx.last_error && on_calls == 1);
    drm_panel_prepare(&ctx.panel); drm_panel_enable(&ctx.panel);
    assert(on_calls == 1 && rails[0].enables == 1 && rails[1].enables == 1);
    if (rail >= 0) {
        if (PERSISTENT) rails[rail].fail_disable = 1;
        else rails[rail].fail_disable_once = 1;
    }
    drm_panel_disable(&ctx.panel); drm_panel_unprepare(&ctx.panel);
    assert(!ctx.panel.enabled && !ctx.powered && !ctx.enabled && reset.value);
    if (rail >= 0) {
        /* Real DRM retains prepared on unprepare failure. No automatic retry
         * is safe: even a one-shot error may have consumed the reference. */
        unsigned long held = rail == 0 ? 0 : BIT(0);
        assert(ctx.panel.prepared && unprepare_result == -EIO);
        assert(ctx.supplies_enabled == held && ctx.supplies_unknown == BIT(rail));
        assert(ctx.supplies_error == -EIO && ctx.last_error == -EIO);
        assert(rails[0].refs == 1 && rails[1].refs == (rail == 1));
        int d0 = rails[0].disables, d1 = rails[1].disables;
        if (!PERSISTENT) rails[rail].fail_disable = 0;
        for (int i = 0; i < 3; i++) {
            drm_panel_prepare(&ctx.panel); drm_panel_enable(&ctx.panel);
            assert(enable_result == -ENODEV && !ctx.panel.enabled);
            assert(ams667uu01_prepare(&ctx.panel) == -EIO);
            assert(ams667uu01_unprepare(&ctx.panel) == -EIO);
            assert(ams667uu01_bl_update(&bl) == -EIO);
            assert(rails[0].disables == d0 && rails[1].disables == d1);
            assert(rails[0].enables == 1 && rails[1].enables == 1 && on_calls == 1);
            assert(ctx.supplies_enabled == held && ctx.supplies_unknown == BIT(rail));
            assert(rails[0].refs == 1 && rails[1].refs == (rail == 1));
            assert(ctx.panel.prepared && !ctx.powered && !ctx.enabled && reset.value);
            assert(ctx.supplies_error == -EIO && ctx.last_error == -EIO);
        }
    } else {
        assert(!ctx.panel.prepared && !unprepare_result);
        assert(!ctx.supplies_enabled && !ctx.supplies_unknown && !ctx.supplies_error);
        assert(!rails[0].refs && !rails[1].refs && !panel_errors);
        drm_panel_prepare(&ctx.panel); drm_panel_enable(&ctx.panel);
        drm_panel_disable(&ctx.panel); drm_panel_unprepare(&ctx.panel);
        assert(on_calls == 2 && !rails[0].refs && !rails[1].refs);
    }
    printf("panel lifecycle rail=%d persistent=%d: real DRM error state and no repeated unknown release PASS\n", rail, PERSISTENT);
}
'''

PANEL_TEST = r'''
int main(void) {
    for (int fail = 0; fail < 3; fail++) {
        struct regulator rails[2] = {0}; struct gpio_desc reset = {1};
        struct regulator_bulk_data supplies[2] = {{&rails[0], "io"}, {&rails[1], "ci"}};
        struct mipi_dsi_device dsi = {0}; struct ams667uu01 ctx = {
            .dsi = &dsi, .supplies = supplies, .reset_gpio = &reset};
        struct backlight_device bl = {&dsi, 1200}; current = &ctx; dsi.ctx = &ctx;
        if (fail < 2) rails[fail].fail_enable = 1; else init_error = -EIO;
        assert(ams667uu01_prepare(&ctx.panel) == -EIO);
        assert(!ctx.powered && !ctx.supplies_enabled && !ctx.supplies_unknown);
        assert(!rails[0].refs && !rails[1].refs && reset.value && ctx.recovery_requested);
        assert(ams667uu01_bl_update(&bl) == -EIO);
        rails[0].fail_enable = rails[1].fail_enable = init_error = 0;
        assert(!ams667uu01_prepare(&ctx.panel) && !ams667uu01_enable(&ctx.panel));
        assert(rails[0].refs == 1 && rails[1].refs == 1 && !ctx.last_error);
        assert(!ams667uu01_disable(&ctx.panel) && !ams667uu01_unprepare(&ctx.panel));
        assert(!rails[0].refs && !rails[1].refs && !ctx.display_requested);
    }
    /* A failed enable unwind must latch the uncertain release, including
     * when the provider fails before consuming its reference. */
    {
        struct regulator rails[2] = {{0}}; struct gpio_desc reset = {1};
        struct regulator_bulk_data supplies[2] = {{&rails[0], "io"}, {&rails[1], "ci"}};
        struct mipi_dsi_device dsi = {0}; struct ams667uu01 ctx = {
            .dsi=&dsi, .supplies=supplies, .reset_gpio=&reset};
        current=&ctx; dsi.ctx=&ctx;
        rails[1].fail_enable=1; rails[0].fail_disable_once=1;
        assert(ams667uu01_prepare(&ctx.panel)==-EIO);
        assert(!ctx.powered && reset.value && rails[0].refs==1 && !rails[1].refs);
        assert(!ctx.supplies_enabled && ctx.supplies_unknown==BIT(0) && ctx.supplies_error==-EIO);
        int enables=rails[0].enables, disables=rails[0].disables;
        rails[1].fail_enable=0;
        for (int i=0; i<3; i++) {
            assert(ams667uu01_prepare(&ctx.panel)==-EIO);
            assert(rails[0].enables==enables && rails[0].disables==disables && rails[0].refs==1);
            assert(!ctx.powered && reset.value && ctx.last_error==-EIO);
        }
    }
    puts("panel enable/init failures: unwind/reset/cache and explicit next modeset PASS");
}
'''


def panel_functions():
    path = "drivers/gpu/drm/panel/panel-samsung-ams667uu01.c"
    names = ("ams667uu01_assert_reset", "ams667uu01_hw_reset",
             "ams667uu01_disable_supplies", "ams667uu01_power_on",
             "ams667uu01_power_off", "ams667uu01_esd_disarm", "ams667uu01_esd_active",
             "ams667uu01_esd_schedule_arm", "ams667uu01_prepare", "ams667uu01_enable",
             "ams667uu01_disable", "ams667uu01_unprepare", "ams667uu01_bl_update",
             "ams667uu01_esd_recover", "ams667uu01_monitor_stop", "ams667uu01_stop")
    return "\n".join(function(path, n) for n in names)


def panel_core():
    return PANEL_CORE + "\n".join(
        function("drivers/gpu/drm/drm_panel.c", "drm_panel_" + n, linkage="void ")
        for n in ("prepare", "enable", "disable", "unprepare"))


MODESET = r'''
#define WARN_ON(c) assert(!(c))
#define drm_dbg_atomic(...) ((void)0)
#define IS_ERR(p) ((uintptr_t)(p) >= (uintptr_t)-4095)
#define PTR_ERR(p) ((intptr_t)(p))
struct drm_connector;
struct drm_atomic_commit;
struct drm_plane { int id; };
struct drm_plane_state { void *color_pipeline; };
struct drm_crtc_state { bool mode_changed, connectors_changed, active_changed, active, enable, no_vblank;
    unsigned connector_mask, plane_mask; int mode; };
struct drm_crtc { struct drm_device *dev; int mutex; };
struct drm_connector_state { struct drm_crtc *crtc; int link_status, max_requested_bpc, color_format; void *best_encoder; };
struct drm_connector_helper_funcs { int (*atomic_check)(struct drm_connector *, struct drm_atomic_commit *); };
struct drm_connector { const struct drm_connector_helper_funcs *helper_private; };
struct drm_encoder;
struct drm_device { struct { int connection_mutex; } mode_config; struct drm_plane planes[3]; };
struct drm_atomic_commit { struct drm_device *dev; struct drm_crtc crtc;
    struct drm_crtc_state old, next; struct drm_plane_state planes[3]; unsigned plane_mask; };
#define for_each_oldnew_crtc_in_state(s,c,o,n,i) \
    for (i=0,c=&(s)->crtc,o=&(s)->old,n=&(s)->next; i<1; i++)
#define for_each_oldnew_connector_in_state(s,c,o,n,i) \
    for (i=0,c=NULL,o=NULL,n=NULL; i<0; i++)
#define drm_for_each_plane_mask(p,d,m) \
    for (int j=0; j<3; j++) if (((p)=&(d)->planes[j]), (m)&BIT(j))
static int plane_error, omit_plane, checks;
static bool drm_modeset_is_locked(int *m) { return true; }
static bool drm_mode_equal(int *a, int *b) { return *a == *b; }
static bool drm_dev_has_vblank(struct drm_device *d) { return true; }
static int handle_conflicting_encoders(struct drm_atomic_commit *s, bool f) { return 0; }
static int update_connector_routing(struct drm_atomic_commit *s, struct drm_connector *c,
    struct drm_connector_state *o, struct drm_connector_state *n, unsigned u) { return 0; }
static bool drm_atomic_crtc_needs_modeset(struct drm_crtc_state *s) { return s->mode_changed; }
static struct drm_crtc_state *drm_atomic_get_old_crtc_state(struct drm_atomic_commit *s, struct drm_crtc *c) { return &s->old; }
static struct drm_crtc_state *drm_atomic_get_new_crtc_state(struct drm_atomic_commit *s, struct drm_crtc *c) { return &s->next; }
static struct drm_plane_state *drm_atomic_get_plane_state(struct drm_atomic_commit *s, struct drm_plane *p) {
    if (plane_error) return (void *)(intptr_t)plane_error;
    if (!omit_plane || p->id != 1) s->plane_mask |= BIT(p->id);
    return &s->planes[p->id];
}
static int drm_atomic_add_affected_colorops(struct drm_atomic_commit *s, struct drm_plane *p) { return 0; }
static int drm_atomic_add_affected_connectors(struct drm_atomic_commit *s, struct drm_crtc *c) { return 0; }
static int drm_atomic_check_valid_clones(struct drm_atomic_commit *s, struct drm_crtc *c) { checks++; return 0; }
static int drm_atomic_add_encoder_bridges(struct drm_atomic_commit *s, struct drm_encoder *e) { return 0; }
static int mode_valid(struct drm_atomic_commit *s) { return 0; }
static int mode_fixup(struct drm_atomic_commit *s) { return 0; }
'''

MODESET_TEST = r'''
int main(void) {
    struct drm_device dev = {.planes={{0},{1},{2}}};
    struct drm_atomic_commit s = {.dev=&dev, .crtc={.dev=&dev}, .old={.plane_mask=3}, .next={.mode=1}};
    assert(!drm_atomic_helper_check_modeset(&dev, &s));
    assert(s.plane_mask == 3 && s.next.mode_changed && checks == 1);
    int errors[] = {-ENOMEM, -EDEADLK};
    for (unsigned i=0; i<2; i++) {
        s.plane_mask=0; plane_error=errors[i];
        assert(drm_atomic_helper_check_modeset(&dev, &s) == errors[i]);
        assert(!s.plane_mask && checks == 1);
    }
    puts("normal KMS modeset: exact affected plane set, errors propagate before clone validation PASS");
}
'''


QCA = r'''
#define HCI_EV_CMD_COMPLETE 14
#define HCI_EV_VENDOR 255
#define HCI_EVENT_HDR_SIZE 2
#define QCA_SET_BAUDRATE_OP 0xfc48
#define QCA_SSR_DUMP_HANDLE 0x0108
#define CMD_TRANS_TIMEOUT 100
#define msecs_to_jiffies(n) (n)
enum { QCA_BAUDRATE_PENDING, QCA_DROP_VENDOR_EVENT };
enum qca_speed_type { QCA_INIT_SPEED, QCA_OPER_SPEED };
enum qca_btsoc_type { QCA_QCA6390, QCA_WCN3950, QCA_WCN3988, QCA_WCN3990,
    QCA_WCN3991, QCA_WCN3998, QCA_WCN6750, QCA_WCN6855, QCA_WCN7850 };
struct completion { bool done; };
struct qca_data { unsigned long flags; struct completion baudrate_done, drop_ev_comp; int baudrate_status; };
struct hci_dev { void *data; };
struct hci_uart { struct qca_data *priv; struct hci_dev *hdev; };
struct hci_event_hdr { u8 evt, plen; };
struct hci_ev_cmd_complete { u8 ncmd; uint16_t opcode; } __attribute__((packed));
struct sk_buff { unsigned int len; u8 data[8]; };
static int forwarded, freed;
static bool flow_disabled, speed_changed, wait_result = true;
static int baudrate_send_error;
static void *hci_get_drvdata(struct hci_dev *d) { return d->data; }
static unsigned int le16_to_cpu(uint16_t v) { return v; }
static int get_unaligned_be16(const u8 *p) { return p[0] * 256 + p[1]; }
static bool test_bit(int bit, unsigned long *v) { return !!(*v & BIT(bit)); }
static bool test_and_clear_bit(int bit, unsigned long *v) {
    bool old = test_bit(bit, v); *v &= ~BIT(bit); return old;
}
static void clear_bit(int bit, unsigned long *v) { *v &= ~BIT(bit); }
static void set_bit(int bit, unsigned long *v) { *v |= BIT(bit); }
static void complete(struct completion *c) { c->done = true; }
static void reinit_completion(struct completion *c) { c->done = false; }
static void kfree_skb(struct sk_buff *s) { freed++; }
static int hci_recv_frame(struct hci_dev *d, struct sk_buff *s) { forwarded++; return 0; }
static int qca_controller_memdump_event(struct hci_dev *d, struct sk_buff *s) { return 0; }
static enum qca_btsoc_type qca_soc_type(struct hci_uart *h) { return QCA_QCA6390; }
static unsigned int qca_get_speed(struct hci_uart *h, enum qca_speed_type t) { return 3000000; }
static unsigned int qca_get_baudrate_value(unsigned int s) { return 14; }
static void hci_uart_set_flow_control(struct hci_uart *h, bool b) { flow_disabled = b; }
static void host_set_baudrate(struct hci_uart *h, unsigned int s) { speed_changed = true; }
static int bt_to_errno(int n) { return EIO; }
static int qca_recv_event(struct hci_dev *d, struct sk_buff *s);
static int response_status;
static int qca_set_baudrate(struct hci_dev *d, unsigned int baud) {
    assert(flow_disabled && !speed_changed);
    if (baudrate_send_error) return baudrate_send_error;
    if (wait_result) {
        struct sk_buff s = {.len=6, .data={14, 4, 1, 0x48, 0xfc, response_status}};
        qca_recv_event(d, &s);
    }
    return 0;
}
static bool wait_for_completion_timeout(struct completion *c, unsigned int t) {
    assert(speed_changed && !flow_disabled);
    return c->done;
}
'''

QCA_TEST = r'''
int main(void) {
    struct qca_data qca = {0};
    struct hci_dev hdev;
    struct hci_uart hu = {&qca, &hdev}; hdev.data = &hu;
    for (int status = 0; status < 256; status++) {
        struct sk_buff s = {.len=6, .data={14,4,1,0x48,0xfc,status}};
        set_bit(QCA_BAUDRATE_PENDING, &qca.flags);
        reinit_completion(&qca.baudrate_done);
        assert(!qca_recv_event(&hdev, &s));
        assert(qca.baudrate_status == status && qca.baudrate_done.done);
        assert(!test_bit(QCA_BAUDRATE_PENDING, &qca.flags) && !forwarded);
    }
    assert(freed == 256);
    struct sk_buff malformed = {.len=5, .data={14,3,1,0x48,0xfc}};
    set_bit(QCA_BAUDRATE_PENDING, &qca.flags);
    qca_recv_event(&hdev, &malformed);
    assert(qca.baudrate_status == -EPROTO && !forwarded);
    struct sk_buff other = {.len=6, .data={14,4,1,0x03,0x0c,0}};
    set_bit(QCA_BAUDRATE_PENDING, &qca.flags);
    qca_recv_event(&hdev, &other);
    assert(forwarded == 1 && test_bit(QCA_BAUDRATE_PENDING, &qca.flags));
    clear_bit(QCA_BAUDRATE_PENDING, &qca.flags);
    other.data[3] = 0x48; other.data[4] = 0xfc;
    qca_recv_event(&hdev, &other);
    assert(forwarded == 2);
    for (int status = 0; status < 256; status++) {
        flow_disabled = speed_changed = false; response_status = status;
        int result = qca_set_speed(&hu, QCA_OPER_SPEED);
        assert((result == 0) == (status == 0 || status == 1));
        assert(speed_changed && !flow_disabled);
    }
    wait_result = false; speed_changed = false;
    assert(qca_set_speed(&hu, QCA_OPER_SPEED) == -ETIMEDOUT);
    assert(!flow_disabled && test_bit(QCA_BAUDRATE_PENDING, &qca.flags));
    baudrate_send_error = -ENOMEM; speed_changed = false;
    assert(qca_set_speed(&hu, QCA_OPER_SPEED) == -ENOMEM);
    assert(!flow_disabled && !test_bit(QCA_BAUDRATE_PENDING, &qca.flags));
    puts("qca: all 256 statuses, malformed/nonmatching/normal HCI responses, bounded wait and RTS cleanup passed");
}
'''

CLOCK = r'''
#define __init
#define CLK_OPS_PARENT_ENABLE BIT(0)
#define CLK_IGNORE_UNUSED BIT(1)
#define lockdep_assert_held(p) ((void)0)
#define trace_clk_disable(c) ((void)0)
#define trace_clk_disable_complete(c) ((void)0)
#define pr_debug(...) ((void)0)
struct clk_hw { int unused; };
struct clk_ops { void (*disable_unused)(struct clk_hw *); void (*disable)(struct clk_hw *); };
struct clk_core { struct clk_core *children, *parent; unsigned long flags; unsigned int enable_count;
    const struct clk_ops *ops; struct clk_hw *hw; const char *name; };
#define hlist_for_each_entry(child, head, member) for (child = *(head); child; child = NULL)
static int parent_error, parent_refs, disables;
static void disable(struct clk_hw *h) { disables++; }
static int clk_core_prepare_enable(struct clk_core *c) {
    if (parent_error) return parent_error;
    parent_refs++; return 0;
}
static void clk_core_disable_unprepare(struct clk_core *c) { assert(parent_refs > 0); parent_refs--; }
static unsigned long clk_enable_lock(void) { return 0; }
static void clk_enable_unlock(unsigned long f) { }
static bool clk_core_is_enabled(struct clk_core *c) { return true; }
'''

CLOCK_TEST = r'''
int main(void) {
    struct clk_ops ops = {.disable = disable};
    struct clk_core parent = {0}, child = {.parent = &parent, .ops = &ops,
        .flags = CLK_OPS_PARENT_ENABLE};
    parent_error = -EIO;
    clk_disable_unused_subtree(&child);
    assert(!disables && !parent_refs);
    parent_error = 0;
    clk_disable_unused_subtree(&child);
    assert(disables == 1 && !parent_refs);
    child.enable_count = 1;
    clk_disable_unused_subtree(&child);
    assert(disables == 1 && !parent_refs);
    child.enable_count = 0; child.flags |= CLK_IGNORE_UNUSED;
    clk_disable_unused_subtree(&child);
    assert(disables == 1 && !parent_refs);
    puts("clk: failed parent enable never disables/unprepares it; successful and skip paths balance references");
}
'''


class CoreFixes(unittest.TestCase):
    def compile_run(self, source, *, assertion=None):
        cc = shutil.which("cc")
        if not cc:
            self.skipTest("native C compiler is required")
        with tempfile.TemporaryDirectory(prefix="lmi-core-test-") as directory:
            path = Path(directory) / "test.c"
            path.write_text(COMMON + source)
            run_command([cc, "-std=gnu11", "-Wall", "-Wextra", "-Werror",
                            "-Wno-unused-parameter", "-Wno-unused-function",
                            str(path), "-o", str(path.with_suffix(""))], check=True, timeout=60)
            fixture.run_fixture(path.with_suffix(""), assertion=assertion, timeout=10)

    def test_recovery_transaction_planes(self):
        source = recovery_transaction()
        self.compile_run(source)
        call = "ret = drm_atomic_add_affected_planes(state, crtc);"
        self.assertEqual(source.count(call), 1)
        mutant = source.replace(call, "ret = 0; /* drm_atomic_add_affected_planes omitted */")
        self.compile_run(mutant,
            assertion='s.plane_mask == 3 && s.next.mode_changed && checks == 1')
        self.compile_run(source.replace("plane_error, omit_plane, checks", "plane_error, omit_plane = 1, checks"),
            assertion='s.plane_mask == 3 && s.next.mode_changed && checks == 1')
        print("normal KMS modeset missing call/plane: same affected-plane oracle rejected both")

    def test_panel_real_irq_to_hotplug(self):
        path = "drivers/gpu/drm/panel/panel-samsung-ams667uu01.c"
        names = ("ams667uu01_esd_disarm", "ams667uu01_esd_active",
                 "ams667uu01_esd_schedule_arm", "ams667uu01_esd_recover")
        funcs = "\n".join(function(path, name) for name in names)
        irq = function(path, "ams667uu01_esd_irq")
        shim = r'''
#define AMS667UU01_ESD_MAX_RECOVERIES 3
#define AMS667UU01_ESD_ARM_RETRY_DELAY 1000
#define AMS667UU01_ESD_ARM_DELAY 2000
#define DRM_MODE_LINK_STATUS_GOOD 0
#define DRM_MODE_LINK_STATUS_BAD 1
#define system_dfl_wq NULL
#define IRQ_NONE 0
#define IRQ_HANDLED 1
typedef int irqreturn_t;
struct gpio_desc { int value; };
struct work_struct { int unused; };
struct delayed_work { struct work_struct work; };
#define to_delayed_work(p) container_of(p, struct delayed_work, work)
struct drm_modeset_lock { struct mutex mutex; };
struct drm_device { struct { struct drm_modeset_lock connection_mutex; } mode_config; };
struct drm_connector_state { int link_status; };
struct drm_connector { struct drm_device *dev; struct drm_connector_state *state; };
struct mipi_dsi_device { int dev; };
struct ams667uu01 {
    struct mutex lock; struct gpio_desc *esd_gpio; struct mipi_dsi_device *dsi;
    struct drm_connector *connector;
    struct delayed_work esd_recover_work, esd_arm_work;
    bool esd_armed, monitoring, stopping, recovery_requested, powered, enabled;
    bool display_requested;
    unsigned esd_recoveries, esd_arm_retries;
    int esd_irq, last_error, supplies_error;
};
static struct ams667uu01 *panel;
static struct work_struct *queued;
static unsigned queued_count, notifications, disarmed;
static int gpiod_get_value_cansleep(struct gpio_desc *g) { return g->value; }
static void disable_irq_nosync(int irq) { assert(irq == 7 && panel->lock.held); disarmed++; }
static bool mod_delayed_work(void *wq, struct delayed_work *work, unsigned long delay)
{ assert(panel->lock.held); queued = &work->work; queued_count++; return true; }
static bool ww_mutex_trylock(struct mutex *lock, void *ctx)
{ assert(!panel->lock.held); if (lock->held) return false; mutex_lock(lock); return true; }
static void drm_modeset_unlock(struct drm_modeset_lock *lock) { mutex_unlock(&lock->mutex); }
static bool msm_kms_queue_panel_recovery(struct drm_connector *c) { return false; }
static void drm_sysfs_connector_hotplug_event(struct drm_connector *connector)
{
    assert(!panel->lock.held && !connector->dev->mode_config.connection_mutex.mutex.held);
    assert(connector == panel->connector && connector->state->link_status == DRM_MODE_LINK_STATUS_BAD);
    notifications++;
}
'''
        main = r'''
int main(void)
{
    struct gpio_desc gpio = {1}; struct drm_device dev = {0};
    struct drm_connector_state state = {DRM_MODE_LINK_STATUS_GOOD};
    struct drm_connector connector = {&dev, &state}; struct mipi_dsi_device dsi = {0};
    struct ams667uu01 ctx = { .esd_gpio = &gpio, .dsi = &dsi, .connector = &connector,
        .esd_armed = true, .monitoring = true, .powered = true, .enabled = true,
        .display_requested = true, .esd_irq = 7 };
    panel = &ctx;
    assert(ams667uu01_esd_irq(7, &ctx) == IRQ_HANDLED);
    assert(disarmed == 1 && !ctx.esd_armed && queued_count == 1);
    assert(queued == &ctx.esd_recover_work.work);
    ams667uu01_esd_recover(queued);
    assert(notifications == 1 && state.link_status == DRM_MODE_LINK_STATUS_BAD);
    assert(ctx.last_error == -EIO && !ctx.recovery_requested);
    assert(ctx.powered && ctx.enabled && !ctx.lock.held);
    assert(ams667uu01_esd_irq(7, &ctx) == IRQ_NONE && queued_count == 1);
    ctx.last_error = 0; ctx.esd_armed = true; ctx.monitoring = false;
    assert(ams667uu01_esd_irq(7, &ctx) == IRQ_NONE && queued_count == 1);
    ctx.monitoring = true; ctx.stopping = true;
    assert(ams667uu01_esd_irq(7, &ctx) == IRQ_NONE && queued_count == 1);
    puts("panel real IRQ -> queued recovery -> link BAD -> hotplug PASS");
}
'''
        self.compile_run(shim + funcs + irq + main)
        mutant = irq.replace("mod_delayed_work(system_dfl_wq, &ctx->esd_recover_work, 0);", "")
        self.assertNotEqual(mutant, irq)
        self.compile_run(shim + funcs + mutant + main,
            assertion='disarmed == 1 && !ctx.esd_armed && queued_count == 1')
        print("panel deleting real IRQ scheduling: negative control rejected")
        mutant = funcs.replace("drm_sysfs_connector_hotplug_event(connector);", "")
        self.assertNotEqual(mutant, funcs)
        self.compile_run(shim + mutant + irq + main,
            assertion='notifications == 1 && state.link_status == DRM_MODE_LINK_STATUS_BAD')
        print("panel deleting real hotplug delivery: negative control rejected")

    def test_panel_faults(self):
        funcs = panel_functions()
        self.compile_run(PANEL + funcs + PANEL_TEST)
        mutant = funcs.replace("ctx->supplies_enabled |= BIT(i);", "")
        self.assertNotEqual(mutant, funcs)
        self.compile_run(PANEL + mutant + PANEL_TEST,
            assertion='!rails[0].refs && !rails[1].refs && !ctx.display_requested')
        print("panel failure unwind missing acquired-rail tracking: negative control rejected")
        # Retain the brightness-restore failure vector with the actual on()
        # callback, rather than treating failed brightness as successful init.
        on = function("drivers/gpu/drm/panel/panel-samsung-ams667uu01.c", "ams667uu01_on")
        shim = re.sub(r"static int ams667uu01_on\([^}]+\}", r'''
static int ams667uu01_send_init_seq(struct ams667uu01 *c) {
    assert(!c->reset_gpio->value); on_calls++; return init_error;
}
struct mipi_dsi_multi_context { struct mipi_dsi_device *dsi; int accum_err; };
static int display_on_calls;
static void mipi_dsi_dcs_set_display_on_multi(struct mipi_dsi_multi_context *dsi) {
    assert(applied_brightness == 266);
    assert(dsi->dsi == current->dsi);
    display_on_calls++;
}
static void mipi_dsi_msleep(struct mipi_dsi_multi_context *dsi, unsigned int ms) {
    assert(display_on_calls == 1 && ms == 20);
}''', PANEL)
        self.assertNotEqual(shim, PANEL)
        main = r'''
int main(void) {
    struct regulator rails[2]={0}; struct gpio_desc reset={1};
    struct regulator_bulk_data supplies[2]={{&rails[0],"io"},{&rails[1],"ci"}};
    struct mipi_dsi_device dsi={0}; struct ams667uu01 c={
        .dsi=&dsi,.supplies=supplies,.reset_gpio=&reset,.brightness=266};
    current=&c; dsi.ctx=&c; brightness_error=-EIO;
    assert(ams667uu01_prepare(&c.panel)==-EIO);
    assert(c.last_error==-EIO && c.recovery_requested && !c.powered && reset.value);
    assert(!c.supplies_enabled && !rails[0].refs && !rails[1].refs && on_calls==1);
    assert(!display_on_calls);
    brightness_error=0;
    assert(!ams667uu01_prepare(&c.panel) && !ams667uu01_enable(&c.panel));
    assert(c.powered && c.enabled && !c.last_error && on_calls==2 && c.brightness==266);
    assert(display_on_calls==1);
    assert(!ams667uu01_disable(&c.panel) && !ams667uu01_unprepare(&c.panel));
    assert(!rails[0].refs && !rails[1].refs);
    puts("real on() brightness failure unwinds rails; explicit modeset restores cache PASS");
}
'''
        self.compile_run(shim + on + funcs + main)
        mutant = on.replace("ret = ams667uu01_write_brightness(ctx, brightness);", "ret = 0;")
        self.assertNotEqual(mutant, on)
        self.compile_run(shim + mutant + funcs + main,
            assertion='applied_brightness == 266')
        print("swallowed real on() brightness error: same failure oracle rejected")

    def test_panel_lifecycle(self):
        funcs = panel_functions()
        for rail, persistent in ((-1, 0), (0, 0), (1, 0), (0, 1), (1, 1)):
            with self.subTest(rail=rail, persistent=persistent):
                defines = f"\n#define FAULT_RAIL {rail}\n#define PERSISTENT {persistent}\n"
                tail = panel_core() + defines + PANEL_LIFECYCLE_TEST
                self.compile_run(PANEL + funcs + tail)
                if rail < 0:
                    mutant = funcs.replace("ctx->powered = true;", "ctx->powered = false;")
                    expected = 'ctx.panel.prepared && ctx.panel.enabled && ctx.powered && ctx.enabled'
                else:
                    mutant = funcs.replace("ctx->supplies_unknown |= BIT(i);", "")
                    expected = 'ctx.supplies_enabled == held && ctx.supplies_unknown == BIT(rail)'
                self.assertNotEqual(mutant, funcs)
                self.compile_run(PANEL + mutant + tail, assertion=expected)
                print(f"panel lifecycle rail={rail} persistent={persistent}: negative control rejected")

    def test_raw_baudrate_status_and_speed(self):
        path = "drivers/bluetooth/hci_qca.c"
        self.compile_run(QCA + function(path, "qca_recv_event")
                         + function(path, "qca_set_speed") + QCA_TEST)

    def test_unused_clock_parent_failure(self):
        self.compile_run(CLOCK + function("drivers/clk/clk.c", "clk_disable_unused_subtree")
                         + CLOCK_TEST)


if __name__ == "__main__":
    unittest.main(verbosity=2)
