#!/usr/bin/env python3
"""Inject transport and supplier failures into the actual core driver functions.

Native stubs check resource ownership, lock order and bounded retry decisions.
These offline checks do not replace DRM/DSI/PLL hardware fault injection.
"""
from pathlib import Path
import re
import shutil
import subprocess
import importlib
import tempfile
import unittest

run_command = importlib.import_module("test-rest-fixes").run_command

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



def recovery_transaction(recovery=None):
    """Observe the real recovery transaction, not identifiers in its text.

    A removed production entry is a failure; an archived source may be passed
    explicitly by an audit reproducer, never as a fallback for the live gate.
    """
    if recovery is None:
        recovery = function("drivers/gpu/drm/panel/panel-samsung-ams667uu01.c",
                            "ams667uu01_esd_commit")
    shim = r'''
#define AMS667UU01_ESD_FENCE_TIMEOUT 1000
#define DRM_MODE_LINK_STATUS_GOOD 0
#define IS_ERR(p) false
#define PTR_ERR(p) (-EIO)
struct drm_device { int unused; };
struct drm_modeset_acquire_ctx { int unused; };
struct drm_crtc { int id; };
struct drm_crtc_state { bool mode_changed; };
struct drm_connector_state { struct drm_crtc *crtc; int link_status; };
struct drm_connector { struct drm_device *dev; struct drm_connector_state *state; };
struct drm_atomic_commit { struct drm_modeset_acquire_ctx *acquire_ctx;
    struct drm_crtc_state crtc; struct drm_connector_state connector;
    unsigned plane_mask; int refs; };
struct ams667uu01 { bool stopping; };
static struct drm_atomic_commit transaction;
static int plane_error, commits, omit_plane;
static struct drm_atomic_commit *drm_atomic_commit_alloc(struct drm_device *dev)
{ memset(&transaction, 0, sizeof(transaction)); transaction.refs = 1; return &transaction; }
static void drm_atomic_commit_put(struct drm_atomic_commit *s) { assert(s->refs == 1); s->refs--; }
static struct drm_crtc_state *drm_atomic_get_crtc_state(struct drm_atomic_commit *s, struct drm_crtc *c) { return &s->crtc; }
static int drm_atomic_add_affected_connectors(struct drm_atomic_commit *s, struct drm_crtc *c)
{ s->connector = (struct drm_connector_state){c, 1}; return 0; }
static int drm_atomic_add_affected_planes(struct drm_atomic_commit *s, struct drm_crtc *c)
{
    /* Plane 0/1 scan out on this CRTC, plane 2 belongs to another CRTC. */
    if (plane_error) return plane_error;
    s->plane_mask = omit_plane ? 1 : 3; return 0;
}
#define for_each_new_connector_in_state(s,c,cs,i) \
    for(i=0,c=NULL,cs=&(s)->connector; (void)c,i<1; i++)
static bool ams667uu01_recovery_cancelled(void *data) { return ((struct ams667uu01 *)data)->stopping; }
static int drm_atomic_helper_commit_with_fence_timeout(struct drm_atomic_commit *s,
        unsigned long timeout, bool (*cancel)(void *), void *data)
{
    assert(timeout == 1000 && s->refs == 1 && s->acquire_ctx);
    assert(s->plane_mask == 3 && s->crtc.mode_changed);
    assert(s->connector.link_status == DRM_MODE_LINK_STATUS_GOOD);
    commits++; return cancel(data) ? -ECANCELED : 0;
}
'''
    main = r'''
int main(void) {
    struct drm_device dev = {0}; struct drm_crtc crtc = {0};
    struct drm_connector_state cs = {&crtc, 1};
    struct drm_connector connector = {&dev, &cs};
    struct drm_modeset_acquire_ctx acquire = {0}; struct ams667uu01 panel = {0};
    assert(!ams667uu01_esd_commit(&panel, &connector, &acquire));
    assert(commits == 1 && transaction.plane_mask == 3 && !transaction.refs);
    plane_error = -ENOMEM;
    assert(ams667uu01_esd_commit(&panel, &connector, &acquire) == -ENOMEM);
    assert(commits == 1 && !transaction.refs);
    plane_error = -EDEADLK;
    assert(ams667uu01_esd_commit(&panel, &connector, &acquire) == -EDEADLK);
    assert(commits == 1 && !transaction.refs);
    plane_error = 0; panel.stopping = true;
    assert(ams667uu01_esd_commit(&panel, &connector, &acquire) == -ECANCELED);
    assert(commits == 2 && !transaction.refs);
    puts("recovery planes: exact affected set, full modeset, helper errors and release PASS");
}
'''
    return shim + recovery + main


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
#define AMS667UU01_ESD_ARM_RETRY_DELAY 1000
#define AMS667UU01_ESD_FENCE_TIMEOUT 1000
#define READ_ONCE(x) (x)
#define DRM_MODE_LINK_STATUS_BAD 1
#define DRM_MODE_LINK_STATUS_GOOD 0
struct regulator { int refs, fail_enable, fail_disable, enables, fail_disable_once; };
struct regulator_bulk_data { struct regulator *consumer; const char *supply; };
static int regulator_enable(struct regulator *r) {
    if (r->fail_enable) return -EIO;
    r->refs++; r->enables++; return 0;
}
static int regulator_disable(struct regulator *r) {
    if (r->fail_disable) return -EIO;
    if (r->fail_disable_once) { r->fail_disable_once--; return -EIO; }
    assert(r->refs > 0); r->refs--; return 0;
}
struct gpio_desc { int value; };
struct work_struct { int unused; };
struct delayed_work { struct work_struct work; };
#define to_delayed_work(p) container_of(p, struct delayed_work, work)
struct drm_crtc_state { bool active, mode_changed; };
struct drm_crtc { struct drm_crtc_state *state; };
struct drm_connector_state { struct drm_crtc *crtc; int link_status; };
struct drm_device { int refs; };
struct drm_connector {
    struct drm_connector_state *state; struct drm_device *dev; int refs;
};
struct drm_modeset_acquire_ctx { int unused; };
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
    struct drm_panel panel;
    struct mipi_dsi_device *dsi;
    struct regulator_bulk_data *supplies;
    struct gpio_desc *reset_gpio;
    struct mutex lock;
    bool powered, enabled, stopping, recovering, recovery_requested, esd_armed, monitoring, display_requested;
    unsigned long supplies_enabled;
    int last_error, esd_irq;
    void *esd_gpio;
    unsigned int esd_recoveries, esd_arm_retries;
    u16 brightness;
    struct delayed_work esd_recover_work, esd_arm_work;
    struct drm_connector *connector;
};
static struct ams667uu01 *current;
struct drm_plane { int unused; };
struct drm_property_blob { int unused; };
struct drm_plane_state { struct drm_property_blob *fb_damage_clips; };
struct drm_atomic_commit {
    struct drm_modeset_acquire_ctx *acquire_ctx;
    struct drm_crtc_state crtc;
    struct drm_connector_state connector;
    struct drm_plane_state plane;
    unsigned plane_mask;
};
static struct drm_atomic_commit atomic_state;
#define for_each_new_plane_in_state(s,p,ps,i) \
    for (i = 0, p = NULL, ps = &(s)->plane; (void)p, i < 1; i++)
#define for_each_new_connector_in_state(s,c,cs,i) \
    for (i = 0, c = NULL, cs = &(s)->connector; (void)c, i < 1; i++)
static int init_error, off_error, reset_count, brightness_error, on_calls;
static unsigned int recover_queued, arm_queued, last_delay, notifications, commits;
static int gpio_value = 1, modeset_error, deadlocks;
static bool kms_locked;
static struct drm_atomic_commit *drm_atomic_commit_alloc(struct drm_device *d) {
    assert(kms_locked);
    memset(&atomic_state, 0, sizeof(atomic_state));
    return &atomic_state;
}
#define IS_ERR(p) false
#define PTR_ERR(p) (-EIO)
static void drm_atomic_commit_put(struct drm_atomic_commit *s) { }
static struct drm_crtc_state *drm_atomic_get_crtc_state(struct drm_atomic_commit *s,
                                                       struct drm_crtc *c) { return &s->crtc; }
static int drm_atomic_add_affected_connectors(struct drm_atomic_commit *s,
                                              struct drm_crtc *c) { return 0; }
static int drm_atomic_add_affected_planes(struct drm_atomic_commit *s,
                                          struct drm_crtc *c) { s->plane_mask = 3; return 0; }
static void drm_property_replace_blob(struct drm_property_blob **p, void *v) { *p = v; }
static int drm_atomic_commit(struct drm_atomic_commit *s);
static int drm_atomic_helper_commit_with_fence_timeout(struct drm_atomic_commit *s, unsigned long t, bool (*cancel)(void *), void *data) { return cancel(data) ? -ECANCELED : drm_atomic_commit(s); }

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
    return brightness_error;
}
static void disable_irq_nosync(int irq) { }
static int gpiod_get_value_cansleep(void *g) { return gpio_value; }
static void mod_delayed_work(void *q, struct delayed_work *w, unsigned int d) {
    if (w == &current->esd_recover_work) { recover_queued++; last_delay = d; }
    else { assert(w == &current->esd_arm_work); arm_queued++; }
}
static void ams667uu01_esd_schedule_arm(struct ams667uu01 *c);
static void drm_connector_get(struct drm_connector *c) { c->refs++; }
static void drm_connector_put(struct drm_connector *c) { assert(c->refs > 0); c->refs--; }
static void drm_dev_get(struct drm_device *d) { d->refs++; }
static void drm_dev_put(struct drm_device *d) { assert(d->refs > 0); d->refs--; }
static bool drm_dev_enter(struct drm_device *d, int *idx) { *idx = 0; return true; }
static void drm_dev_exit(int idx) { }
static void drm_modeset_acquire_init(struct drm_modeset_acquire_ctx *c, int flags) { }
static int drm_modeset_lock_all_ctx(struct drm_device *d,
                                    struct drm_modeset_acquire_ctx *a) {
    assert(!current->lock.held && !current->recovering && !kms_locked);
    if (deadlocks) { deadlocks--; return -EDEADLK; }
    kms_locked = true; return 0;
}
static int drm_modeset_backoff(struct drm_modeset_acquire_ctx *a) {
    kms_locked = false; return 0;
}
static void drm_modeset_drop_locks(struct drm_modeset_acquire_ctx *a) { kms_locked = false; }
static void drm_modeset_acquire_fini(struct drm_modeset_acquire_ctx *a) { }
static void drm_kms_helper_connector_hotplug_event(struct drm_connector *c) {
    assert(!kms_locked && !current->lock.held); notifications++;
}
struct backlight_device { struct mipi_dsi_device *dsi; u16 brightness; };
static void *bl_get_data(struct backlight_device *b) { return b->dsi; }
static void *mipi_dsi_get_drvdata(struct mipi_dsi_device *d) { return d->ctx; }
static u16 backlight_get_brightness(struct backlight_device *b) { return b->brightness; }
'''

PANEL_COMMIT = r'''
static void ams667uu01_esd_schedule_arm(struct ams667uu01 *c) {
    if (ams667uu01_esd_active(c))
        mod_delayed_work(system_dfl_wq, &c->esd_arm_work, 1000);
}
static int drm_atomic_commit(struct drm_atomic_commit *s) {
    assert(kms_locked && current->recovering && !current->lock.held);
    assert(s->plane_mask == 3 && s->crtc.mode_changed && !s->plane.fb_damage_clips);
    assert(s->connector.link_status == DRM_MODE_LINK_STATUS_GOOD);
    commits++;
    if (modeset_error) return modeset_error;
    ams667uu01_disable(&current->panel);
    if (!ams667uu01_unprepare(&current->panel)) {
        if (!ams667uu01_prepare(&current->panel)) {
            ams667uu01_enable(&current->panel);
            struct backlight_device bl = {current->dsi, current->brightness};
            ams667uu01_bl_update(&bl);
        }
    }
    return 0; /* DRM does not propagate panel callback errors. */
}
'''

PANEL_CORE = r'''
/* No followers or backlight: execute the real DRM lifecycle wrappers. */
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
static int prepare_result, enable_result;
static int observe_prepare(struct drm_panel *p) {
    return prepare_result = ams667uu01_prepare(p);
}
static int observe_enable(struct drm_panel *p) {
    return enable_result = ams667uu01_enable(p);
}
static const struct drm_panel_funcs panel_funcs = {
    .prepare = observe_prepare, .enable = observe_enable,
    .disable = ams667uu01_disable, .unprepare = ams667uu01_unprepare,
};
'''

PANEL_LIFECYCLE_TEST = r'''
int main(void) {
    struct regulator rails[2] = {0};
    struct regulator_bulk_data supplies[2] = {{&rails[0], "vddio"}, {&rails[1], "vci"}};
    struct gpio_desc reset = {1};
    struct mipi_dsi_device dsi = {0};
    struct ams667uu01 ctx = {.panel = {.funcs = &panel_funcs}, .dsi = &dsi,
                            .supplies = supplies, .reset_gpio = &reset};
    struct backlight_device bl = {&dsi, 1200};
    int rail = FAULT_RAIL;
    current = &ctx; dsi.ctx = &ctx;

    drm_panel_prepare(&ctx.panel); drm_panel_enable(&ctx.panel);
    assert(ctx.panel.prepared && ctx.panel.enabled && ctx.powered && ctx.enabled);
    assert(!reset.value && !ctx.last_error && on_calls == 1);
    /* Repeated prepare/enable must keep the normal path at one init/reference. */
    drm_panel_prepare(&ctx.panel); drm_panel_enable(&ctx.panel);
    assert(on_calls == 1 && rails[0].enables == 1 && rails[1].enables == 1);

    if (rail >= 0) {
        if (PERSISTENT) rails[rail].fail_disable = 1;
        else rails[rail].fail_disable_once = 1;
    }
    drm_panel_disable(&ctx.panel); drm_panel_unprepare(&ctx.panel);
    assert(!ctx.panel.prepared && !ctx.panel.enabled);
    assert(!ctx.powered && !ctx.enabled && reset.value);
    if (rail >= 0) {
        unsigned long held = rail == 0 ? BIT(0) : BIT(0) | BIT(1);
        assert(panel_errors == 1 && ctx.last_error == -EIO);
        assert(ams667uu01_bl_update(&bl) == -EIO);
        assert(ctx.supplies_enabled == held);
        assert(rails[0].refs == 1 && rails[1].refs == (rail == 1));
        for (int attempt = 0; PERSISTENT && attempt < 3; attempt++) {
            int errors = panel_errors;
            drm_panel_prepare(&ctx.panel); drm_panel_enable(&ctx.panel);
            assert(prepare_result == -EIO && enable_result == -ENODEV);
            assert(!ctx.panel.prepared && !ctx.panel.enabled);
            assert(!ctx.powered && !ctx.enabled && reset.value);
            assert(ctx.last_error == -EIO && panel_errors == errors + 2);
            assert(ams667uu01_bl_update(&bl) == -EIO);
            assert(ctx.supplies_enabled == held && on_calls == 1);
            assert(rails[0].enables == 1 && rails[1].enables == 1);
            assert(rails[0].refs == 1 && rails[1].refs == (rail == 1));
        }
        rails[rail].fail_disable = 0;
        /* Exactly the next prepare/enable retries release before reinitializing. */
        drm_panel_prepare(&ctx.panel); drm_panel_enable(&ctx.panel);
        assert(!prepare_result && !enable_result && on_calls == 2);
        assert(ctx.panel.prepared && ctx.panel.enabled && ctx.powered && ctx.enabled);
        assert(!ctx.last_error && !reset.value);
        assert(ctx.supplies_enabled == (BIT(0) | BIT(1)));
        assert(rails[0].refs == 1 && rails[1].refs == 1);
        assert(rails[0].enables == 2 && rails[1].enables == 2);
        drm_panel_disable(&ctx.panel); drm_panel_unprepare(&ctx.panel);
    } else {
        assert(!panel_errors && !ctx.last_error && on_calls == 1);
    }
    assert(!ctx.supplies_enabled && !rails[0].refs && !rails[1].refs);
    assert(!ctx.panel.prepared && !ctx.panel.enabled && reset.value);
    if (rail < 0) puts("panel lifecycle: normal on_calls=1, balanced references");
    else printf("panel lifecycle: %s %s failure, next-cycle init restored, no reference leak\n",
                supplies[rail].supply, PERSISTENT ? "persistent" : "one-shot");
    return 0;
}
'''

PANEL_TEST = r'''
int main(void) {
    struct regulator rails[2] = {0};
    struct gpio_desc reset = {1};
    struct regulator_bulk_data supplies[2] = {{&rails[0], "vddio"}, {&rails[1], "vci"}};
    struct drm_crtc_state crtc_state = {.active = true};
    struct drm_crtc crtc = {&crtc_state};
    struct drm_connector_state conn_state = {&crtc, 0};
    struct drm_device dev = {0};
    struct drm_connector conn = {&conn_state, &dev, 0};
    struct mipi_dsi_device dsi = {0};
    struct ams667uu01 ctx = {.dsi = &dsi, .supplies = supplies,
                            .connector = &conn, .esd_gpio = &ctx, .reset_gpio = &reset, .monitoring = true};
    struct backlight_device bl = {&dsi, 1200};
    current = &ctx; dsi.ctx = &ctx;

    /* Second-rail enable failure must unwind the first rail. */
    rails[1].fail_enable = 1;
    assert(ams667uu01_prepare(&ctx.panel) == -EIO);
    assert(!ctx.powered && !ctx.supplies_enabled && rails[0].refs == 0);
    assert(ams667uu01_bl_update(&bl) == -EIO);

    /* A failed rollback retains its exact reference, without re-enabling. */
    rails[0].fail_disable = 1;
    assert(ams667uu01_prepare(&ctx.panel) == -EIO);
    assert(ctx.supplies_enabled == BIT(0) && rails[0].refs == 1);
    int enables = rails[0].enables;
    assert(ams667uu01_prepare(&ctx.panel) == -EIO);
    assert(rails[0].enables == enables && rails[0].refs == 1);
    rails[0].fail_disable = rails[1].fail_enable = 0;
    assert(!ams667uu01_prepare(&ctx.panel));
    assert(!ams667uu01_enable(&ctx.panel));
    assert(rails[0].refs == 1 && rails[1].refs == 1);

    /* A failed upper rail must leave the remaining shutdown order intact. */
    rails[1].fail_disable = 1;
    assert(!ams667uu01_unprepare(&ctx.panel));
    assert(ctx.last_error == -EIO && reset.value && !ctx.powered);
    assert(ctx.supplies_enabled == (BIT(0) | BIT(1)));
    assert(rails[0].refs == 1 && rails[1].refs == 1);
    rails[1].fail_disable = 0;

    /* Per-rail shutdown survives partial failure and retries the held rail. */
    rails[0].fail_disable = 1;
    assert(!ams667uu01_unprepare(&ctx.panel));
    assert(ctx.last_error == -EIO && reset.value && !ctx.powered);
    assert(ctx.supplies_enabled == BIT(0));
    assert(rails[0].refs == 1 && rails[1].refs == 0 && !ctx.powered);
    rails[0].fail_disable = 0;
    assert(!ams667uu01_prepare(&ctx.panel));
    assert(rails[0].refs == 1 && rails[1].refs == 1);
    assert(!ams667uu01_enable(&ctx.panel));

    /* Failure after one recovery keeps retrying with no powered/enabled panel. */
    init_error = -EIO; recover_queued = notifications = commits = 0;
    for (unsigned int attempt = 1; attempt <= 3; attempt++) {
        ams667uu01_esd_recover(&ctx.esd_recover_work.work);
        assert(ctx.esd_recoveries == attempt && commits == attempt);
        assert(!ctx.powered && !ctx.enabled && !ctx.recovering);
        assert(ctx.last_error == -EIO && conn_state.link_status == DRM_MODE_LINK_STATUS_BAD);
        assert(ams667uu01_bl_update(&bl) == -EIO);
        assert(ctx.recovery_requested == (attempt < 3));
        assert(recover_queued == (attempt < 3 ? attempt : 2));
        if (attempt < 3) assert(last_delay == (1000U << (attempt - 1)));
    }
    ams667uu01_esd_recover(&ctx.esd_recover_work.work);
    assert(commits == 3 && notifications == 3 && !dev.refs && !conn.refs);

    /* An external full modeset resets the fault and permits another incident. */
    init_error = 0;
    assert(!ams667uu01_prepare(&ctx.panel));
    assert(!ams667uu01_enable(&ctx.panel));
    assert(!ctx.last_error && !ctx.esd_recoveries);
    deadlocks = 1;
    ams667uu01_esd_recover(&ctx.esd_recover_work.work);
    assert(ctx.powered && ctx.enabled && !ctx.last_error && !ctx.recovery_requested);
    assert(!ctx.recovering && !kms_locked && !dev.refs && !conn.refs);

    /* Failed brightness restoration is a failed recovery, with a retry. */
    ctx.esd_recoveries = 0; brightness_error = -EIO;
    ams667uu01_esd_recover(&ctx.esd_recover_work.work);
    assert(ctx.last_error == -EIO && ctx.recovery_requested);
    assert(ams667uu01_bl_update(&bl) == -EIO);
    brightness_error = 0;
    ams667uu01_esd_recover(&ctx.esd_recover_work.work);
    assert(!ctx.last_error && !ctx.recovery_requested);

    /* A continuously asserted line cannot cause unlimited successful resets. */
    ctx.esd_recoveries = 3;
    unsigned int before = commits;
    ams667uu01_esd_recover(&ctx.esd_recover_work.work);
    assert(commits == before && ctx.last_error == -EIO);

    /* An external blank cancels a pending retry even if it was already queued. */
    ctx.last_error = 0; ctx.esd_recoveries = 0;
    ctx.recovery_requested = true;
    ams667uu01_disable(&ctx.panel);
    assert(!ctx.recovery_requested);
    ams667uu01_unprepare(&ctx.panel);
    ams667uu01_esd_recover(&ctx.esd_recover_work.work);
    assert(commits == before && !ctx.supplies_enabled);

    /* A stale event after blanking, or shutdown, cannot power the panel up. */
    crtc_state.active = false;
    ams667uu01_esd_recover(&ctx.esd_recover_work.work);
    ctx.stopping = true;
    ams667uu01_esd_recover(&ctx.esd_recover_work.work);
    assert(commits == before && !ctx.lock.held);
    puts("panel: regulator rollback, partial disable, fault reporting, 3 retries, lock backoff and cancellation passed");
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
    def compile_run(self, source):
        cc = shutil.which("cc")
        if not cc:
            self.skipTest("native C compiler is required")
        with tempfile.TemporaryDirectory(prefix="lmi-core-test-") as directory:
            path = Path(directory) / "test.c"
            path.write_text(COMMON + source)
            run_command([cc, "-std=gnu11", "-Wall", "-Wextra", "-Werror",
                            "-Wno-unused-parameter", "-Wno-unused-function",
                            str(path), "-o", str(path.with_suffix(""))], check=True, timeout=60)
            run_command([str(path.with_suffix(""))], check=True, timeout=10)

    def test_recovery_transaction_planes(self):
        self.compile_run(recovery_transaction())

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
        with self.assertRaises(subprocess.CalledProcessError):
            self.compile_run(shim + funcs + mutant + main)
        print("panel deleting real IRQ scheduling: negative control rejected")
        mutant = funcs.replace("drm_sysfs_connector_hotplug_event(connector);", "")
        self.assertNotEqual(mutant, funcs)
        with self.assertRaises(subprocess.CalledProcessError):
            self.compile_run(shim + mutant + irq + main)
        print("panel deleting real hotplug delivery: negative control rejected")

    def test_panel_faults(self):
        path = "drivers/gpu/drm/panel/panel-samsung-ams667uu01.c"
        names = ["ams667uu01_assert_reset", "ams667uu01_hw_reset",
                 "ams667uu01_disable_supplies", "ams667uu01_power_on",
                 "ams667uu01_power_off", "ams667uu01_esd_disarm",
                 "ams667uu01_esd_active", "ams667uu01_prepare",
                 "ams667uu01_enable", "ams667uu01_disable", "ams667uu01_unprepare",
                 "ams667uu01_bl_update"]
        self.compile_run(PANEL + "\n".join(function(path, n) for n in names)
                         + PANEL_COMMIT + function(path, "ams667uu01_recovery_cancelled") + function(path, "ams667uu01_esd_commit")
                         + function(path, "ams667uu01_esd_recover")
                         + PANEL_TEST)

    def test_panel_lifecycle(self):
        path = "drivers/gpu/drm/panel/panel-samsung-ams667uu01.c"
        names = ["ams667uu01_assert_reset", "ams667uu01_hw_reset",
                 "ams667uu01_disable_supplies", "ams667uu01_power_on",
                 "ams667uu01_power_off", "ams667uu01_esd_disarm",
                 "ams667uu01_esd_active", "ams667uu01_prepare",
                 "ams667uu01_enable", "ams667uu01_disable", "ams667uu01_unprepare",
                 "ams667uu01_bl_update"]
        source = PANEL + "\n".join(function(path, n) for n in names) + PANEL_COMMIT
        source += PANEL_CORE + "\n".join(
            function("drivers/gpu/drm/drm_panel.c", "drm_panel_" + n, linkage="void ")
            for n in ("prepare", "enable", "disable", "unprepare"))
        for rail, persistent in ((-1, 0), (0, 0), (1, 0), (0, 1), (1, 1)):
            with self.subTest(rail=rail, persistent=persistent):
                defines = f"\n#define FAULT_RAIL {rail}\n#define PERSISTENT {persistent}\n"
                self.compile_run(source + defines + PANEL_LIFECYCLE_TEST)

    def test_raw_baudrate_status_and_speed(self):
        path = "drivers/bluetooth/hci_qca.c"
        self.compile_run(QCA + function(path, "qca_recv_event")
                         + function(path, "qca_set_speed") + QCA_TEST)

    def test_unused_clock_parent_failure(self):
        self.compile_run(CLOCK + function("drivers/clk/clk.c", "clk_disable_unused_subtree")
                         + CLOCK_TEST)


if __name__ == "__main__":
    unittest.main(verbosity=2)
