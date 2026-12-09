#!/usr/bin/env python3
"""Fault-inject real panel/KMS/regulator functions; no hardware claims."""
from pathlib import Path
import importlib.util
import os
import re
import subprocess
import importlib
import tempfile
import unittest

fixture = importlib.import_module("test-rest-fixes")
run_command = fixture.run_command

ROOT = Path(__file__).resolve().parents[2]
PANEL = "drivers/gpu/drm/panel/panel-samsung-ams667uu01.c"
spec = importlib.util.spec_from_file_location("core", ROOT / "lmi/tests/test-core-fixes.py")
core = importlib.util.module_from_spec(spec)
spec.loader.exec_module(core)


def function(path, name, linkage="static "):
    source = (ROOT / path).read_text()
    match = re.search(r"^" + linkage + (r"[\w *\t\n]+?" if linkage == "static " else "") + r"\b" + re.escape(name)
                      + r"\([^;{}]*\)\s*\{", source, re.M)
    if not match:
        raise ValueError(f"function definition missing: {name}")
    start, opening = match.start(), match.end() - 1
    depth, end = 1, opening + 1
    while depth:
        depth += (source[end] == "{") - (source[end] == "}")
        end += 1
    return source[start:end]


def run_c(source, *, assertion=None):
    with tempfile.TemporaryDirectory(prefix="lmi-gpu-") as tmp:
        src, exe = Path(tmp) / "test.c", Path(tmp) / "test"
        src.write_text(fixture.BOUNDED_PTHREAD + source)
        run_command(["cc", "-std=gnu11", "-Wall", "-Wextra", "-Werror",
                        "-Wno-unused-parameter", "-Wno-unused-function", "-pthread",
                        "-fsanitize=undefined", "-fno-sanitize-recover=all",
                        str(src), "-o", str(exe)], check=True, timeout=60)
        fixture.run_fixture(exe, assertion=assertion)


def regulator_fixture():
    path = 'drivers/regulator/core.c'
    shim = r"""
#include <assert.h>
#include <stdbool.h>
#include <stdio.h>
#include <errno.h>
#include <string.h>
static int warnings;
#define WARN(c,...) ({ bool condition = !!(c); if (condition) { warnings++; \
    fprintf(stderr, "WARN %s:%d\n", __FILE__, __LINE__); } condition; })
#define lockdep_assert_held_once(...) ((void)0)
#define rdev_err(...) ((void)0)
#define dev_err(...) ((void)0)
#define ERR_PTR(x) (x)
#define REGULATOR_CHANGE_STATUS 1
#define NOTIFY_STOP_MASK 0x8000
#define REGULATOR_EVENT_PRE_DISABLE 1
#define REGULATOR_EVENT_ABORT_DISABLE 2
#define REGULATOR_EVENT_DISABLE 3
#define REGULATOR_EVENT_ENABLE 4
#define PM_SUSPEND_ON 0
#define BIT(x) (1UL << (x))
#define AMS667UU01_NUM_SUPPLIES 2
#define usleep_range(...) ((void)0)
typedef unsigned short u16;
struct regulator;
struct regulator_dev {
unsigned use_count; struct regulator *supply, *consumer;
struct { bool always_on; } *constraints;
struct { int n_coupled; } coupling_desc;
bool hw; int fail_disable, fail_load, fail_balance, fail_enable;
int load, disables, enables;
};
struct regulator { struct regulator_dev *rdev; unsigned enable_count; int uA_load; };
static int regulator_ops_is_valid(struct regulator_dev *r, int op) { return 1; }
static int _notifier_call_chain(struct regulator_dev *r, int event, void *p) { return 0; }
static int _regulator_is_enabled(struct regulator_dev *r) { return r->hw; }
static int _regulator_do_disable(struct regulator_dev *r) {
r->disables++; if(r->fail_disable) { r->fail_disable--; return -EIO; } r->hw=false; return 0;
}
static int _regulator_do_enable(struct regulator_dev *r) {
r->enables++; if(r->fail_enable) { r->fail_enable--; return -EIO; } r->hw=true; return 0;
}
static int drms_uA_update(struct regulator_dev *r) {
r->load = r->consumer->enable_count ? r->consumer->uA_load : 0;
if (r->fail_load) { r->fail_load--; return -EIO; } return 0;
}
static int regulator_balance_voltage(struct regulator_dev *r, int state) {
if (r->fail_balance) { r->fail_balance--; return -EIO; } return 0;
}
static int _regulator_disable(struct regulator *r);
"""
    functions = '\n'.join(function(path,n) for n in (
        '_regulator_handle_consumer_enable', '_regulator_handle_consumer_disable',
        '_regulator_enable', '_regulator_disable'))
    return shim, functions


class GpuFixes(unittest.TestCase):
    def test_negative_control_requires_target_assertion(self):
        expected = '0 && "target behavior"'
        with self.assertRaises(subprocess.CalledProcessError):
            run_c('int main(void) { missing_identifier; }', assertion=expected)
        wait = 'int main(void) { sem_t s; sem_init(&s, 0, 0); sem_wait(&s); }'
        with self.assertRaisesRegex(AssertionError, 'got 124'):
            run_c(wait, assertion=expected)
        prefix = '#include <assert.h>\nint main(void) { '
        with self.assertRaisesRegex(AssertionError, 'unrelated fixture assertion'):
            run_c(prefix + 'assert(0 && "unrelated fixture assertion"); }',
                  assertion=expected)
        run_c(prefix + f'assert({expected}); }}', assertion=expected)

    def test_panel_requires_regulator(self):
        panel = "DRM_PANEL_SAMSUNG_AMS667UU01"
        with tempfile.TemporaryDirectory(prefix="lmi-panel-config-") as tmp:
            out = Path(tmp)
            kconfig = out / "Kconfig"
            inputs = ("DRM", "OF", "GPIOLIB", "DRM_BRIDGE", "DRM_MIPI_DSI",
                      "BACKLIGHT_CLASS_DEVICE", "REGULATOR")
            kconfig.write_text(
                "".join(f'config {name}\n\tbool "{name}"\n' for name in inputs)
                + 'config DRM_KMS_HELPER\n\tbool\n'
                + 'config TEST_PANEL_FRAMEWORK\n\tdef_bool DRM\n\tselect DRM_PANEL\n'
                + 'source "drivers/gpu/drm/panel/Kconfig"\n'
            )
            for enabled in (True, False):
                config = out / ".config"
                config.write_text(
                    "".join(f"CONFIG_{name}=y\n" for name in inputs[:-1])
                    + ("CONFIG_REGULATOR=y\n" if enabled else
                       "# CONFIG_REGULATOR is not set\n")
                    + f"CONFIG_{panel}=y\n"
                )
                run_command(
                    ["make", "-s", f"O={out}", f"KBUILD_KCONFIG={kconfig}",
                     "olddefconfig"], cwd=ROOT, check=True, timeout=60,
                    env={**os.environ, "KCONFIG_CONFIG": str(config)},
                )
                self.assertEqual(f"CONFIG_{panel}=y" in config.read_text().splitlines(),
                                 enabled, f"REGULATOR={int(enabled)}")

    def test_panel_probe_requires_both_supply_providers(self):
        probe = function(PANEL, "ams667uu01_probe")
        probe = probe.split("ctx->reset_gpio = ", 1)[0]
        run_c(r'''
#include <assert.h>
#include <stdbool.h>
#include <string.h>
typedef unsigned int u32;
#define ERR_PTR(e) ((void *)(long)(e))
#define PTR_ERR(p) ((long)(p))
#define IS_ERR(p) ((unsigned long)(p) >= (unsigned long)-4095)
#define DRM_MODE_CONNECTOR_DSI 0
#define AMS667UU01_NUM_SUPPLIES 2
#define EPROBE_DEFER 517
#define GFP_KERNEL 0
struct device { int unused; };
struct mipi_dsi_device { struct device dev; };
struct regulator_bulk_data { const char *supply; void *consumer; };
struct ams667uu01 {
    struct mipi_dsi_device *dsi;
    struct regulator_bulk_data *supplies;
    int lock;
};
static const struct regulator_bulk_data ams667uu01_supply_table[] = {
    {.supply="vddio"}, {.supply="vci"}
};
static struct regulator_bulk_data supplies[2];
static struct ams667uu01 panel;
static int lookup_error[2], supplies_found;
#define devm_drm_panel_alloc(...) (&panel)
#define mutex_init(...)
#define mipi_dsi_set_drvdata(...)
#define dev_err_probe(dev, err, ...) (err)
static void *devm_kmemdup_array(struct device *dev, const void *src,
                                unsigned count, unsigned size, int gfp)
{
    assert(count==2 && size==sizeof(*supplies));
    return memcpy(supplies, src, count * size);
}
static void *devm_regulator_get_optional(struct device *dev, const char *name)
{
    int i = !strcmp(name, "vci");
    if (lookup_error[i])
        return ERR_PTR(lookup_error[i]);
    supplies_found++;
    return &supplies[i];
}
static int devm_regulator_bulk_get_const(struct device *dev, int count,
                                         const struct regulator_bulk_data *src,
                                         struct regulator_bulk_data **out)
{
    *out = devm_kmemdup_array(dev, src, count, sizeof(*src), GFP_KERNEL);
    for (int i=0; i<count; i++) {
        if (lookup_error[i] == -EPROBE_DEFER)
            return -EPROBE_DEFER;
        /* NORMAL_GET supplies a dummy for an absent regulator. */
        (*out)[i].consumer = &supplies[i];
    }
    return 0;
}
''' + probe + r'''
    (void)bridge;
    (void)default_brightness;
    (void)ret;
    return 0;
}
int main(void)
{
    struct mipi_dsi_device dsi={0};
    for (int i=0; i<2; i++) {
        supplies_found=0;
        lookup_error[i]=-ENODEV;
        assert(ams667uu01_probe(&dsi)==-ENODEV && supplies_found==i);
        supplies_found=0;
        lookup_error[i]=-EPROBE_DEFER;
        assert(ams667uu01_probe(&dsi)==-EPROBE_DEFER && supplies_found==i);
        lookup_error[i]=0;
    }
    supplies_found=0;
    assert(!ams667uu01_probe(&dsi) && supplies_found==2);
}
''')

    def test_panel_actual_brightness(self):
        fixture = core.PANEL.replace("u16 brightness;", "u16 brightness, actual_brightness;", 1)
        fixture = fixture.replace("struct mipi_dsi_device {",
                                  "struct mipi_dsi_device { unsigned long mode_flags;", 1)
        fixture = re.sub(r"static int ams667uu01_write_brightness\([^\n]*\n[^}]*}\n",
                         "", fixture)
        fixture = fixture.replace("static u16 applied_brightness;\n", "", 1)
        shim = r'''
#define MIPI_DSI_MODE_LPM 1
#define READ_ONCE(x) (x)
static int dsi_writes;
static int mipi_dsi_dcs_set_display_brightness_large(struct mipi_dsi_device *dsi, u16 b)
{
    assert(!(dsi->mode_flags & MIPI_DSI_MODE_LPM));
    dsi_writes++;
    return brightness_error;
}
'''
        callbacks = "\n".join(function(PANEL, name) for name in (
            "ams667uu01_write_brightness", "ams667uu01_bl_update", "ams667uu01_bl_get"))
        run_c(core.COMMON + fixture + shim + callbacks + r'''
int main(void)
{
    struct mipi_dsi_device dsi = {.mode_flags=MIPI_DSI_MODE_LPM};
    struct ams667uu01 c = {.dsi=&dsi,.powered=true,.enabled=true};
    struct backlight_device bl = {.dsi=&dsi,.brightness=200};
    dsi.ctx=&c;
    current=&c;
    (void)system_dfl_wq;
    assert(!panel_errors);
    assert(!ams667uu01_bl_update(&bl));
    assert(ams667uu01_bl_get(&bl)==200);
    bl.brightness=300;
    brightness_error=-EIO;
    assert(ams667uu01_bl_update(&bl)==-EIO && c.brightness==300);
    assert(ams667uu01_bl_get(&bl)==200);
    c.enabled=c.powered=false;
    bl.brightness=400;
    assert(!ams667uu01_bl_update(&bl) && c.brightness==400 && dsi_writes==2);
    assert(!ams667uu01_bl_get(&bl));
    brightness_error=0;
    assert(!ams667uu01_write_brightness(&c, c.brightness));
    c.enabled=c.powered=true;
    assert(ams667uu01_bl_get(&bl)==400 && dsi_writes==3);
    c.last_error=-EIO;
    assert(ams667uu01_bl_get(&bl)==-EIO && dsi.mode_flags==MIPI_DSI_MODE_LPM);
}
''')

    def test_gpu_pending_irq(self):
        fn = function("drivers/gpu/drm/msm/msm_gpu.c", "msm_gpu_hw_init", "int ")
        run_c(r'''
#include <assert.h>
#include <stdbool.h>
struct msm_gpu;
struct msm_gpu_funcs { int (*hw_init)(struct msm_gpu *); };
struct msm_gpu {
    bool lock, needs_hw_init, irq_enabled;
    int irq;
    const struct msm_gpu_funcs *funcs;
};
static int depth, init_error, handled;
static bool rings_ready;
#define WARN_ON(cond) assert(!(cond))
#define mutex_is_locked(lock) (*(lock))
static void disable_irq(int irq) { depth++; }
static void enable_irq(int irq)
{
    assert(depth > 0);
    if (!--depth) {
        assert(rings_ready);
        handled++;
    }
}
static int init(struct msm_gpu *gpu)
{
    assert(depth > 0);
    rings_ready = !init_error;
    return init_error;
}
''' + fn + r'''
int main(void)
{
    const struct msm_gpu_funcs funcs = {.hw_init=init};
    struct msm_gpu gpu = {.lock=true,.needs_hw_init=true,.irq=1,.funcs=&funcs};
    depth=1;
    init_error=-EIO;
    assert(msm_gpu_hw_init(&gpu)==-EIO);
    assert(!handled && depth==1 && gpu.needs_hw_init);
    init_error=0;
    assert(!msm_gpu_hw_init(&gpu));
    assert(handled==1 && !depth && !gpu.needs_hw_init);
    gpu.needs_hw_init=true;
    init_error=-EIO;
    assert(msm_gpu_hw_init(&gpu)==-EIO);
    assert(handled==1 && depth==1 && gpu.needs_hw_init);
    init_error=0;
    assert(!msm_gpu_hw_init(&gpu));
    assert(handled==2 && !depth);
}
''')
        msm = "drivers/gpu/drm/msm/msm_gpu.c"
        adreno = "drivers/gpu/drm/msm/adreno/adreno_device.c"
        self.assertNotIn("request_irq", function(msm, "msm_gpu_init", "int "))
        irq_init = function(msm, "msm_gpu_irq_init", "int ")
        self.assertIn("IRQF_NO_AUTOEN", irq_init)
        bind = function(adreno, "adreno_bind")
        self.assertLess(bind.index("dev_pm_opp_of_find_icc_paths"),
                        bind.index("msm_gpu_irq_init"))
        unbind = function(adreno, "adreno_unbind")
        self.assertLess(unbind.index("adreno_gpu_quiesce"), unbind.index("->destroy"))
        quiesce = function(adreno, "adreno_gpu_quiesce", "void ")
        self.assertLess(quiesce.index("msm_gpu_irq_fini"), quiesce.index("msm_gpu_drain"))
        self.assertLess(quiesce.index("msm_gpu_drain"), quiesce.index("msm_devfreq_cleanup"))
        fini = function(msm, "msm_gpu_irq_fini", "void ")
        self.assertLess(fini.index("devm_free_irq"), fini.index("kthread_flush_worker"))

    def test_gpu_irq_retirement_drains_before_destroy(self):
        fini = function("drivers/gpu/drm/msm/msm_gpu.c", "msm_gpu_irq_fini", "void ")
        run_c(r'''
#include <assert.h>
#include <stdbool.h>
#define scoped_guard(type, lock) for (bool held=true; held; held=false)
struct platform_device { int dev; };
struct msm_gpu {
    struct platform_device *pdev;
    bool irq_enabled;
    int irq, lock, hangcheck_timer, recover_work, worker;
};
static bool timer_pending=true, irq_in_flight=true, recover_pending, retire_pending;
static void timer_shutdown_sync(int *timer) { timer_pending=false; }
static void devm_free_irq(int *dev, int irq, struct msm_gpu *gpu)
{
    assert(!timer_pending && irq_in_flight);
    recover_pending=true;
    irq_in_flight=false;
}
static void kthread_flush_work(int *work)
{
    assert(!irq_in_flight && !timer_pending);
    if (recover_pending) {
        recover_pending=false;
        retire_pending=true;
    }
}
static void kthread_flush_worker(int worker)
{
    /* A recovery before the worker barrier queues retire after the barrier. */
    retire_pending=false;
    if (recover_pending)
        kthread_flush_work(NULL);
}
''' + fini + r'''
int main(void)
{
    struct platform_device pdev={0};
    struct msm_gpu gpu={.pdev=&pdev,.irq_enabled=true,.irq=1};
    msm_gpu_irq_fini(&gpu);
    assert(!irq_in_flight && !recover_pending && !retire_pending);
    assert(!gpu.irq && !gpu.irq_enabled);
}
''')

    def test_master_teardown(self):
        # Pause the real recovery at its trylock; real detach must drain it
        # before revoking the borrowed connector. No in-worker commit exists.
        common = core.COMMON.replace('#include <assert.h>',
            '#include <assert.h>\n#include <stdatomic.h>')
        common = common.replace('struct mutex { bool held; };',
            'struct mutex { bool held; pthread_mutex_t native; };')
        common = common.replace('assert(!m->held); m->held = true;',
            'assert(!pthread_mutex_lock(&m->native)); m->held = true;')
        common = common.replace('assert(m->held); m->held = false;',
            'assert(m->held); m->held = false; assert(!pthread_mutex_unlock(&m->native));')
        panel = core.PANEL.replace('static struct ams667uu01 *current;', r'''
static struct ams667uu01 *current;
static sem_t acquiring, resume, draining;
static pthread_t worker;
static atomic_bool detached;
static void drain(struct delayed_work *w);
''')
        panel = panel.replace('w->queued = false; }', 'drain(w); }')
        panel = panel.replace('assert(!current->lock.held); trylocks++;',
            'sem_post(&acquiring); sem_wait(&resume); trylocks++;')
        shim = r'''
struct drm_bridge { struct ams667uu01 *ctx; };
static struct ams667uu01 *bridge_to_ams667uu01(struct drm_bridge *b) { return b->ctx; }
static int panel_puts;
static void drm_panel_put(struct drm_panel *p) { panel_puts++; }
static void drain(struct delayed_work *w) {
    if (w == &current->esd_recover_work) {
        sem_post(&draining); assert(!pthread_join(worker, NULL));
    }
    w->queued = false;
}
'''
        funcs = core.panel_functions() + '\n'.join(function(PANEL, n) for n in (
            'ams667uu01_bridge_detach', 'ams667uu01_bridge_hpd_enable', 'ams667uu01_bridge_destroy'))
        main = r'''
static void *recover(void *p) {
    struct ams667uu01 *c = p; ams667uu01_esd_recover(&c->esd_recover_work.work); return NULL;
}
static void *detach(void *p) { ams667uu01_bridge_detach(p); detached = true; return NULL; }
int main(void) {
    struct drm_device dev = {0}; struct drm_connector_state state = {0};
    struct drm_connector connector = {&state, &dev}; struct mipi_dsi_device dsi = {0};
    struct ams667uu01 c = {.connector=&connector, .dsi=&dsi, .esd_gpio=&c,
        .monitoring=true, .display_requested=true, .powered=true, .enabled=true, .esd_armed=true};
    struct drm_bridge bridge = {&c}; pthread_t teardown; current=&c;
    sem_init(&acquiring,0,0); sem_init(&resume,0,0); sem_init(&draining,0,0);
    assert(!pthread_create(&worker,NULL,recover,&c)); sem_wait(&acquiring);
    assert(!pthread_create(&teardown,NULL,detach,&bridge)); sem_wait(&draining);
    assert(!atomic_load(&detached) && c.connector == &connector && !c.monitoring && !c.esd_armed);
    sem_post(&resume); assert(!pthread_join(teardown,NULL));
    assert(atomic_load(&detached) && !c.connector && !notifications && !c.recovery_requested);
    assert(!dev.mode_config.connection_mutex.mutex.held);
    c.connector=&connector; c.last_error=0;
    ams667uu01_bridge_hpd_enable(&bridge); assert(c.monitoring && arm_queued==1);
    ams667uu01_bridge_destroy(&bridge); assert(panel_puts==1);
    bridge.ctx=NULL; ams667uu01_bridge_destroy(&bridge); assert(panel_puts==1);
    puts("detach drains real work before connector revocation; no stale uevent; rebind PASS");
}
'''
        run_c(common + panel + shim + funcs + main)
        mutant = funcs.replace('ctx->monitoring = false;', 'ctx->monitoring = true;')
        self.assertNotEqual(mutant, funcs)
        run_c(common + panel + shim + mutant + main,
              assertion='!atomic_load(&detached) && c.connector == &connector && '
                        '!c.monitoring && !c.esd_armed')
        print('detach missing monitor exclusion: negative control rejected')

    def test_fence_deadline_and_rollback(self):
        # A busy KMS lock must neither block the worker nor consume the fault.
        funcs = core.panel_functions()
        main = r'''
int main(void) {
    struct drm_device dev = {0}; struct drm_connector_state state={0};
    struct drm_connector connector={&state,&dev}; struct mipi_dsi_device dsi={0};
    struct ams667uu01 c={.connector=&connector,.dsi=&dsi,.esd_gpio=&c,
        .monitoring=true,.display_requested=true,.powered=true,.enabled=true};
    current=&c; struct mutex *busy=&dev.mode_config.connection_mutex.mutex;
    mutex_lock(busy);
    for (unsigned i=1;i<=5;i++) {
        c.esd_recover_work.queued=false;
        ams667uu01_esd_recover(&c.esd_recover_work.work);
        assert(trylocks==(int)i && busy->held);
        assert(!c.lock.held && !notifications && c.powered && c.enabled);
        assert(c.esd_recover_work.queued && c.recovery_requested);
    }
    assert(recover_queued==5 && c.last_error==-EIO && last_delay);
    mutex_unlock(busy);
    c.esd_recover_work.queued=false;
    ams667uu01_esd_recover(&c.esd_recover_work.work);
    assert(notifications==1 && state.link_status==DRM_MODE_LINK_STATUS_BAD);
    assert(!busy->held && !c.lock.held && !c.recovery_requested && !c.esd_recover_work.queued);
    c.recovery_requested=true; c.stopping=true; int before=trylocks;
    ams667uu01_esd_recover(&c.esd_recover_work.work);
    assert(trylocks==before && notifications==1);
    puts("busy old-commit lock: fault retained until unlocked, cancellation PASS");
}
'''
        source = core.COMMON + core.PANEL + funcs + main
        run_c(source)
        # Simulate the old blocking acquire contract while KMS is already held.
        mutant = core.PANEL.replace('if (m->held) return false;',
                                    'assert(!m->held && "blocking KMS acquire behind old commit");')
        self.assertNotEqual(mutant, core.PANEL)
        run_c(core.COMMON + mutant + funcs + main,
            assertion='!m->held && "blocking KMS acquire behind old commit"')
        print('recovery blocking KMS acquire: negative control rejected')
        # Preserve the ordinary upstream commit and error-unwind vectors from
        # the former combined fixture; only the removed timeout API is obsolete.
        shim = r"""
#include <assert.h>
#include <stdbool.h>
#include <errno.h>
#include <stdio.h>
#include <string.h>
#define EXPORT_SYMBOL(x)
#define EXPORT_SYMBOL_GPL(x)
#define min(a,b) ((a) < (b) ? (a) : (b))
#define msecs_to_jiffies(x) (x##UL)
#define time_after_eq(a,b) ((long)((a) - (b)) >= 0)
#define INIT_WORK(w, f) ((void)(w), (void)(f))
struct drm_device;
struct drm_atomic_commit;
static int drm_atomic_helper_commit(struct drm_device *, struct drm_atomic_commit *, bool);
struct drm_plane_state;
struct drm_plane;
struct drm_plane_helper_funcs {
    void (*end_fb_access)(struct drm_plane *, struct drm_plane_state *);
    void (*cleanup_fb)(struct drm_plane *, struct drm_plane_state *);
};
struct drm_plane { const struct drm_plane_helper_funcs *helper_private; };
struct fence { unsigned long signal_at; int refs, error; };
struct drm_plane_state { struct fence *fence; int pins; };
struct drm_mode_config_funcs { int (*atomic_commit)(struct drm_device *, struct drm_atomic_commit *, bool); };
struct drm_device { struct { const struct drm_mode_config_funcs *funcs; } mode_config; };
struct drm_atomic_commit {
    struct drm_device *dev; bool async_update; int commit_work, refs;
    struct drm_plane planes[2]; struct drm_plane_state states[2];
};
#define for_each_new_plane_in_state(s,p,ps,i) \
    for (i=0; i<2 && (p=&(s)->planes[i], ps=&(s)->states[i], (void)p, true); i++)
static unsigned long jiffies, cancel_at;
static int swaps, tails, unpins, ended, swap_error, normal_waits, wait_error;
static void *system_dfl_wq;
static void cleanup(struct drm_plane *p, struct drm_plane_state *s) { assert(s->pins == 1); s->pins--; unpins++; }
static void end_access(struct drm_plane *p, struct drm_plane_state *s) { ended++; }
static const struct drm_plane_helper_funcs plane_funcs = {end_access, cleanup};
static void set_fence_deadline(struct drm_device *d, struct drm_atomic_commit *s) { }
static void dma_fence_put(struct fence *f) { assert(f->refs > 1); f->refs--; }
static long dma_fence_wait_timeout(struct fence *f, bool intr, unsigned long timeout) {
    assert(intr && timeout > 0 && timeout <= 20);
    if (f->error) return f->error;
    if (f->signal_at <= jiffies) return 1;
    if (f->signal_at <= jiffies + timeout) { jiffies = f->signal_at; return 1; }
    jiffies += timeout; return 0;
}
static bool cancelled(void *data) { return cancel_at && jiffies >= cancel_at; }
static int drm_atomic_helper_prepare_planes(struct drm_device *d, struct drm_atomic_commit *s) {
    for (int i=0;i<2;i++) { s->states[i].pins++; s->states[i].fence->refs++; } return 0;
}
static void drm_atomic_helper_unprepare_planes(struct drm_device *, struct drm_atomic_commit *);
static int drm_atomic_helper_setup_commit(struct drm_atomic_commit *s, bool nonblock) { return 0; }
static int drm_atomic_check_only(struct drm_atomic_commit *s) { return 0; }
static int drm_atomic_helper_wait_for_fences(struct drm_device *d, struct drm_atomic_commit *s, bool pre) {
    normal_waits++; if (wait_error) return wait_error;
    for (int i=0;i<2;i++) { dma_fence_put(s->states[i].fence); s->states[i].fence = NULL; } return 0;
}
static int drm_atomic_helper_swap_state(struct drm_atomic_commit *s, bool stall) { if (swap_error) return swap_error; swaps++; return 0; }
static void drm_atomic_commit_get(struct drm_atomic_commit *s) { s->refs++; }
static void commit_tail(struct drm_atomic_commit *s) { tails++; drm_atomic_helper_unprepare_planes(s->dev,s); s->refs--; }
static void commit_work(void) { }
static void queue_work(void *q, int *w) { assert(0); }
static void drm_atomic_helper_async_commit(struct drm_device *d, struct drm_atomic_commit *s) { assert(0); }
"""
        path = "drivers/gpu/drm/drm_atomic_helper.c"
        commit = function(path, "drm_atomic_helper_commit", linkage="int ").replace(
            "int drm_atomic_helper_commit(", "static int drm_atomic_helper_commit(")
        unprepare = function(path, "drm_atomic_helper_unprepare_planes", linkage="void ").replace(
            "void drm_atomic_helper_unprepare_planes(", "static void drm_atomic_helper_unprepare_planes(")
        main = r"""
static void init(struct drm_atomic_commit *s, struct drm_device *d, struct fence f[2]) {
    memset(s,0,sizeof(*s)); s->dev=d; s->refs=1;
    for(int i=0;i<2;i++) { f[i]=(struct fence){.signal_at=10000,.refs=1}; s->states[i].fence=&f[i]; s->planes[i].helper_private=&plane_funcs; }
    swaps=tails=unpins=ended=swap_error=normal_waits=wait_error=0;
}
static void release(struct drm_atomic_commit *s, struct fence f[2]) {
    for(int i=0;i<2;i++) { if(s->states[i].fence) { dma_fence_put(s->states[i].fence); s->states[i].fence=NULL; } assert(f[i].refs==1 && s->states[i].pins==0); }
    assert(s->refs==1 && unpins==2 && ended==2);
}
int main(void) {
    const struct drm_mode_config_funcs funcs={drm_atomic_helper_commit};
    struct drm_device d={.mode_config={&funcs}}; struct drm_atomic_commit s; struct fence f[2];
    init(&s,&d,f); assert(!drm_atomic_helper_commit(&d,&s,false));
    assert(normal_waits==1 && swaps==1 && tails==1); release(&s,f);
    init(&s,&d,f); wait_error=-EINTR;
    assert(drm_atomic_helper_commit(&d,&s,false)==-EINTR);
    assert(normal_waits==1 && !swaps && !tails); release(&s,f);
    init(&s,&d,f); swap_error=-EDEADLK;
    assert(drm_atomic_helper_commit(&d,&s,false)==-EDEADLK);
    assert(normal_waits==1 && !swaps && !tails); release(&s,f);
    puts("normal commit and EINTR/EDEADLK unwind: pins/fence/state references balanced PASS");
}
"""
        run_c(shim + unprepare + commit + main)
        mutant = commit.replace("drm_atomic_helper_unprepare_planes(dev, state);", "")
        self.assertNotEqual(mutant, commit)
        run_c(shim + unprepare + mutant + main,
            assertion='f[i].refs==1 && s->states[i].pins==0')
        print("normal commit missing production unwind: original ownership oracle rejected")

    def test_regulator_warn_oracle(self):
        shim, functions = regulator_fixture()
        main = r"""
int main(void) {
    struct regulator_dev rd = {0}; struct regulator reg = { .rdev = &rd };
    assert(_regulator_disable(&reg) == -EIO);
    assert(warnings == 1);
    fprintf(stderr, "unbalanced disable: ret=%d warnings=%d\n", -EIO, warnings);
    warnings = 0;
    rd.constraints = &(typeof(*rd.constraints)){false}; rd.consumer = &reg;
    rd.use_count = 1; rd.hw = true; reg.enable_count = 1;
    assert(!_regulator_disable(&reg)); assert(!warnings);
    return 0;
}
"""
        run_c(shim + functions + main)
        # The same zero-WARN oracle must reject a deterministic real warning.
        mutant = main.replace('assert(warnings == 1);', 'assert(!warnings);')
        run_c(shim + functions + mutant,
            assertion='!warnings')
        print('WARN oracle: expected warning=1; zero-warning negative control rejected')

    def test_regulator_late_failure(self):
        shim, functions = regulator_fixture()
        panel_shim = r"""
static int regulator_enable(struct regulator *r) { return _regulator_enable(r); }
static int regulator_disable(struct regulator *r) { return _regulator_disable(r); }
struct regulator_bulk_data { struct regulator *consumer; const char *supply; };
struct ams667uu01 {
    struct regulator_bulk_data *supplies;
    unsigned long supplies_enabled, supplies_unknown;
    int supplies_error;
    bool reset, powered;
    struct { int dev; } *dsi;
};
static void ams667uu01_assert_reset(struct ams667uu01 *c) { c->reset = true; }
static void ams667uu01_hw_reset(struct ams667uu01 *c) { c->reset = false; }
static int ams667uu01_on(struct ams667uu01 *c, u16 brightness) { return 0; }
"""
        panel_functions = function(PANEL, 'ams667uu01_disable_supplies') + function(PANEL, 'ams667uu01_power_on')
        main = r"""
int main(void) {
    for (int fault=0; fault<6; fault++) {
        struct regulator_dev rd[3] = {0}; struct regulator regs[3];
        for(int i=0;i<3;i++) {
            rd[i].constraints = &(typeof(*rd[i].constraints)){false};
            rd[i].use_count=1; rd[i].hw=true;
            regs[i]=(struct regulator){&rd[i],1,100}; rd[i].consumer=&regs[i]; rd[i].load=100;
        }
        rd[1].supply=&regs[2];
        struct regulator_bulk_data supplies[2]={{&regs[0],"io"},{&regs[1],"ci"}};
        struct ams667uu01 panel={.supplies=supplies,.supplies_enabled=3};
        switch(fault) {
        case 0: rd[2].fail_disable=1; break;
        case 1: rd[1].fail_load=1; break;
        case 2: rd[1].coupling_desc.n_coupled=2; rd[1].fail_balance=1; break;
        case 3: rd[2].fail_load=1; break;
        case 4: rd[1].fail_disable=1; break;
        case 5: rd[2].fail_disable=1; rd[1].fail_enable=1; break;
        }
        assert(ams667uu01_disable_supplies(&panel)==-EIO);
        assert(panel.supplies_enabled==1 && panel.supplies_unknown==2);
        assert(panel.supplies_error==-EIO && panel.reset && !warnings);
        struct regulator before_regs[3]; struct regulator_dev before_rd[3];
        memcpy(before_regs,regs,sizeof(regs)); memcpy(before_rd,rd,sizeof(rd));
        assert(ams667uu01_power_on(&panel,100)==-EIO);
        assert(ams667uu01_disable_supplies(&panel)==-EIO);
        assert(!memcmp(before_regs,regs,sizeof(regs)) && !memcmp(before_rd,rd,sizeof(rd)));
        assert(!warnings && panel.reset);
    }
    for (int shared=0; shared<3; shared++) {
        struct regulator_dev rd[2]={0}; struct regulator regs[2];
        for(int i=0;i<2;i++) {
            rd[i].constraints=&(typeof(*rd[i].constraints)){false};
            rd[i].use_count=1; rd[i].hw=true;
            regs[i]=(struct regulator){&rd[i],1,0}; rd[i].consumer=&regs[i];
        }
        if(shared==1) rd[1].use_count=2;
        if(shared==2) regs[1].enable_count=2;
        struct regulator_bulk_data supplies[2]={{&regs[0],"io"},{&regs[1],"ci"}};
        struct ams667uu01 panel={.supplies=supplies,.supplies_enabled=3};
        assert(!ams667uu01_disable_supplies(&panel));
        assert(!panel.supplies_enabled && !panel.supplies_unknown && !panel.supplies_error);
        assert(regs[1].enable_count==(shared==2) && rd[1].use_count==(shared!=0));
        assert(rd[1].hw==(shared!=0) && !warnings);
    }
    {
        struct regulator_dev rd[2]={0}; struct regulator regs[2];
        for(int i=0;i<2;i++) {
            rd[i].constraints=&(typeof(*rd[i].constraints)){false};
            regs[i]=(struct regulator){&rd[i],0,0}; rd[i].consumer=&regs[i];
        }
        rd[1].fail_enable=1;
        struct regulator_bulk_data supplies[2]={{&regs[0],"io"},{&regs[1],"ci"}};
        struct ams667uu01 panel={.supplies=supplies};
        assert(ams667uu01_power_on(&panel,100)==-EIO && panel.reset);
        assert(!panel.supplies_enabled && !panel.supplies_unknown && !panel.supplies_error);
        assert(!regs[0].enable_count && !regs[1].enable_count);
        assert(!ams667uu01_power_on(&panel,100) && panel.supplies_enabled==3);
        assert(!ams667uu01_disable_supplies(&panel) && !warnings);
    }
    puts("G15 six late/early supply failures latch uncertainty; no extra enable/disable/WARN on retry PASS");
}
"""
        run_c(shim + functions + panel_shim + panel_functions + main)
        mutant = panel_functions.replace('ctx->supplies_unknown |= BIT(i);', '')
        self.assertNotEqual(mutant, panel_functions)
        run_c(shim + functions + panel_shim + mutant + main,
            assertion='panel.supplies_enabled==1 && panel.supplies_unknown==2')
        print('G15 missing uncertainty tracking: negative control rejected')


    def test_ordinary_prepare_failure(self):
        funcs = core.panel_functions() + core.panel_core() + r'''
struct drm_bridge { struct ams667uu01 *ctx; int encoder; };
static struct drm_connector *new_connector;
static struct drm_connector *drm_atomic_get_new_connector_for_encoder(struct drm_atomic_commit *s, int e) { return new_connector; }
static struct ams667uu01 *bridge_to_ams667uu01(struct drm_bridge *b) { return b->ctx; }
static bool ams667uu01_bridge_self_refresh(struct drm_bridge *b, struct drm_atomic_commit *s, bool e) { return false; }
'''
        funcs += '\n'.join(function(PANEL,n) for n in (
            'ams667uu01_bridge_disable','ams667uu01_bridge_hpd_enable','ams667uu01_bridge_pre_enable'))
        main = r'''
int main(void) {
    struct regulator rails[2]={0}; struct gpio_desc reset={1};
    struct regulator_bulk_data supplies[2]={{&rails[0],"io"},{&rails[1],"ci"}};
    struct drm_device dev={0}; struct drm_connector_state state={0};
    struct drm_connector conn={&state,&dev}; struct mipi_dsi_device dsi={0};
    struct ams667uu01 c={.panel={.funcs=&panel_funcs}, .supplies=supplies,
        .reset_gpio=&reset,.dsi=&dsi,.monitoring=true};
    struct drm_bridge bridge={.ctx=&c}; current=&c; dsi.ctx=&c; new_connector=&conn;
    init_error=-EIO; ams667uu01_bridge_pre_enable(&bridge,NULL); drm_panel_enable(&c.panel);
    assert(c.connector==&conn && prepare_result==-EIO && !c.panel.prepared && !c.powered && !c.enabled);
    assert(c.display_requested && c.recovery_requested && recover_queued==1);
    ams667uu01_esd_recover(&c.esd_recover_work.work);
    assert(notifications==1 && state.link_status==DRM_MODE_LINK_STATUS_BAD);
    assert(!c.powered && !c.enabled && !c.recovery_requested && c.last_error==-EIO);
    // The real normal modeset owner must invoke prepare; work never fakes it.
    init_error=0; ams667uu01_bridge_pre_enable(&bridge,NULL); drm_panel_enable(&c.panel);
    assert(c.panel.prepared && c.panel.enabled && c.powered && c.enabled && !c.last_error);
    assert(on_calls==2 && rails[0].refs==1 && rails[1].refs==1);
    ams667uu01_bridge_disable(&bridge,NULL); drm_panel_unprepare(&c.panel);
    init_error=-EIO; ams667uu01_bridge_pre_enable(&bridge,NULL);
    assert(c.recovery_requested && !c.panel.enabled);
    ams667uu01_bridge_disable(&bridge,NULL);
    assert(!c.recovery_requested && !c.display_requested);
    unsigned before=notifications; ams667uu01_esd_recover(&c.esd_recover_work.work);
    assert(notifications==before && !c.powered);
    // A request made with the monitor off is delivered once after HPD enable.
    c.monitoring=false; recover_queued=0; drm_panel_prepare(&c.panel);
    assert(c.recovery_requested && !recover_queued);
    ams667uu01_bridge_hpd_enable(&bridge); assert(recover_queued==1);
    ams667uu01_esd_recover(&c.esd_recover_work.work); assert(notifications==before+1);
    puts("normal prepare error -> BAD uevent -> explicit next modeset; blank cancellation and HPD resume PASS");
}
'''
        run_c(core.COMMON + core.PANEL + funcs + main)
        for old, expected in (
            ('ctx->connector = drm_atomic_get_new_connector_for_encoder(state, bridge->encoder);',
             'c.connector==&conn && prepare_result==-EIO && !c.panel.prepared && !c.powered && !c.enabled'),
            ('ctx->display_requested = false;', '!c.recovery_requested && !c.display_requested'),
        ):
            mutant=funcs.replace(old, '')
            self.assertNotEqual(mutant,funcs)
            run_c(core.COMMON + core.PANEL + mutant + main, assertion=expected)
        print('normal prepare missing connector/blank cancellation: negative controls rejected')

    def test_damage_duplicate(self):
        # Execute the DPU caller and generic duplicate, rather than asserting
        # the deleted panel recovery entry contains a helper's name.
        dpu = function('drivers/gpu/drm/msm/disp/dpu1/dpu_plane.c', 'dpu_plane_duplicate_state')
        duplicate = function('drivers/gpu/drm/drm_atomic_state_helper.c',
                             '__drm_atomic_helper_plane_duplicate_state', linkage='void ')
        shim = core.COMMON + r'''
#include <stdlib.h>
#define GFP_KERNEL 0
#define DPU_ERROR(...) ((void)0)
#define DPU_ERROR_PLANE(p,...) ((void)(p))
#define DPU_DEBUG_PLANE(p,...) ((void)(p))
struct drm_framebuffer { int refs; };
struct drm_plane_state {
    struct drm_framebuffer *fb; void *fence, *commit, *fb_damage_clips; bool color_mgmt_changed;
};
struct drm_plane { struct drm_plane_state *state; };
struct dpu_plane { struct drm_plane base; };
struct dpu_plane_state { struct drm_plane_state base; bool pending; };
#define to_dpu_plane_state(p) container_of(p,struct dpu_plane_state,base)
#define to_dpu_plane(p) container_of(p,struct dpu_plane,base)
static int alloc_error;
static void *kmemdup(void *p,size_t size,int flags) {
    if (alloc_error) return NULL;
    void *v=malloc(size); assert(v); return memcpy(v,p,size);
}
static void drm_framebuffer_get(struct drm_framebuffer *f) { f->refs++; }
'''
        main = r'''
int main(void) {
    struct drm_framebuffer fb={1};
    struct dpu_plane_state old={.base={&fb,&old,&old,&old,true},.pending=true};
    struct dpu_plane p={.base={&old.base}};
    struct drm_plane_state *next=dpu_plane_duplicate_state(&p.base);
    assert(next && next->fb==&fb && fb.refs==2 && !next->fb_damage_clips && !next->fence && !next->commit);
    assert(old.base.fb_damage_clips==&old && !next->color_mgmt_changed);
    assert(!to_dpu_plane_state(next)->pending && old.pending);
    free(next); alloc_error=1;
    assert(!dpu_plane_duplicate_state(&p.base) && fb.refs==2);
    assert(!dpu_plane_duplicate_state(NULL)); p.base.state=NULL;
    assert(!dpu_plane_duplicate_state(&p.base));
    puts("real DPU duplicate -> generic state copy: damage/fence/commit cleared, refs/allocation errors PASS");
}
'''
        run_c(shim + duplicate + dpu + main)
        for old, expected in (
            ('__drm_atomic_helper_plane_duplicate_state(plane, &pstate->base);',
             'next && next->fb==&fb && fb.refs==2 && !next->fb_damage_clips && !next->fence && !next->commit'),
            ('pstate->pending = false;', '!to_dpu_plane_state(next)->pending && old.pending'),
        ):
            mutant = dpu.replace(old, '')
            self.assertNotEqual(mutant,dpu)
            run_c(shim + duplicate + mutant + main, assertion=expected)
        print('DPU missing real duplicate call/pending reset: same behavioral oracle rejected both')

    def test_msm_panel_recovery_commit_order(self):
        path = 'drivers/gpu/drm/msm/msm_kms.c'
        shim = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#define DRM_MODE_LINK_STATUS_BAD 1
#define DRM_MODE_LINK_STATUS_GOOD 0
#define WRITE_ONCE(dst, src) ((dst) = (src))
#define ERR_PTR(err) ((void *)(intptr_t)(err))
#define PTR_ERR(ptr) ((intptr_t)(ptr))
#define IS_ERR(ptr) ((uintptr_t)(ptr) > (uintptr_t)-4096)
struct drm_modeset_acquire_ctx { bool locked; };
struct drm_crtc_commit { bool hw_done, flip_done, cleanup_done; };
static bool completion_done(bool *completion) { return *completion; }
struct drm_crtc_state { bool active, self_refresh_active, mode_changed; };
struct drm_crtc { struct drm_crtc_state *state; };
struct drm_connector_state { struct drm_crtc *crtc; int link_status; };
struct drm_connector { struct drm_connector_state *state; };
struct drm_atomic_commit {
    struct drm_modeset_acquire_ctx *acquire_ctx;
    struct drm_connector_state connector;
    struct drm_crtc_state crtc;
};
struct drm_device;
struct mode_config_funcs {
    int (*atomic_commit)(struct drm_device *, struct drm_atomic_commit *, bool);
};
struct drm_device { bool master_mutex, master; struct {
    bool mutex;
    const struct mode_config_funcs *funcs;
} mode_config; };
struct msm_kms { struct drm_device *dev; struct drm_atomic_commit *panel_recovery_commit; };

static bool blocked_modeset, pending = true;
static int alloc_error, check_error, commit_error, staged, submitted;
static struct drm_crtc_commit dependency = { true, true, true };
static struct drm_atomic_commit next;
static struct msm_kms kms;
static bool mutex_trylock(bool *held)
{
    if (*held) return false;
    *held = true;
    return true;
}
static void mutex_unlock(bool *held) { assert(*held); *held = false; }
static void drm_modeset_acquire_init(struct drm_modeset_acquire_ctx *ctx, int flags)
{ ctx->locked = false; }
static int msm_recovery_trylock_all(struct drm_device *dev, struct drm_modeset_acquire_ctx *ctx)
{
    assert(dev->mode_config.mutex && dev->master_mutex);
    ctx->locked = true;
    return blocked_modeset ? -EBUSY : 0;
}
static struct drm_atomic_commit *drm_atomic_commit_alloc(struct drm_device *dev)
{
    assert(dev->mode_config.mutex && !staged);
    if (alloc_error) return NULL;
    staged++;
    return &next;
}
static struct drm_crtc_state *drm_atomic_get_crtc_state(struct drm_atomic_commit *state,
                                                      struct drm_crtc *crtc)
{ assert(state->acquire_ctx->locked); state->crtc = *crtc->state; return &state->crtc; }
static struct drm_connector_state *drm_atomic_get_connector_state(struct drm_atomic_commit *state,
                                                                 struct drm_connector *connector)
{ state->connector = *connector->state; return &state->connector; }
static int drm_atomic_check_only(struct drm_atomic_commit *state)
{
    assert(state->crtc.mode_changed && state->connector.link_status == DRM_MODE_LINK_STATUS_GOOD);
    return check_error;
}
static bool msm_panel_recovery_pending(struct msm_kms *dev_kms, unsigned int seq)
{ assert(dev_kms == &kms && seq == 7); return pending; }
static void drm_atomic_commit_put(struct drm_atomic_commit *state)
{ assert(staged == 1 && state->acquire_ctx->locked); staged--; }
static void drm_modeset_drop_locks(struct drm_modeset_acquire_ctx *ctx) { ctx->locked = false; }
static void drm_modeset_acquire_fini(struct drm_modeset_acquire_ctx *ctx) { assert(!ctx->locked); }
static int atomic_commit(struct drm_device *dev, struct drm_atomic_commit *state, bool nonblock)
{
    assert(dev->mode_config.mutex && dev->master_mutex && state->acquire_ctx->locked);
    assert(state == kms.panel_recovery_commit && !nonblock && pending);
    submitted++;
    return commit_error;
}
'''
        dependency = r'''
static bool msm_recovery_dependencies_idle(struct drm_atomic_commit *state)
{ assert(state->acquire_ctx->locked); return msm_recovery_commit_idle(&dependency); }
'''
        test = r'''
int main(void)
{
    const struct mode_config_funcs funcs = { atomic_commit };
    struct drm_device dev = { .mode_config.funcs = &funcs };
    struct drm_crtc_state crtc_state = { .active = true };
    struct drm_crtc crtc = { &crtc_state };
    struct drm_connector_state conn_state = { &crtc, DRM_MODE_LINK_STATUS_BAD };
    struct drm_connector conn = { &conn_state };
    kms.dev = &dev;

    dev.master = true;
    assert(msm_panel_recover(&kms, &conn, 7) == -EBUSY && !dev.master_mutex);
    dev.master = false;
    blocked_modeset = true;
    assert(msm_panel_recover(&kms, &conn, 7) == -EBUSY && !staged);
    blocked_modeset = false;
    dependency.hw_done = false;
    assert(msm_panel_recover(&kms, &conn, 7) == -EBUSY && !submitted);
    dependency.hw_done = true;
    dependency.flip_done = false;
    assert(msm_panel_recover(&kms, &conn, 7) == -EBUSY && !submitted);
    dependency.flip_done = true;
    dependency.cleanup_done = false;
    assert(msm_panel_recover(&kms, &conn, 7) == -EBUSY && !submitted);
    dependency.cleanup_done = true;
    alloc_error = 1;
    assert(msm_panel_recover(&kms, &conn, 7) == -ENOMEM && !staged);
    alloc_error = 0;
    check_error = -EINVAL;
    assert(msm_panel_recover(&kms, &conn, 7) == -EINVAL && !staged);
    check_error = 0;
    pending = false;
    assert(msm_panel_recover(&kms, &conn, 7) == -ECANCELED && !submitted);
    pending = true;
    crtc_state.active = false;
    assert(msm_panel_recover(&kms, &conn, 7) == -ECANCELED && !submitted);
    crtc_state.active = true;
    commit_error = -EBUSY;
    assert(msm_panel_recover(&kms, &conn, 7) == -EBUSY && submitted == 1);
    assert(!kms.panel_recovery_commit && !staged);
    commit_error = 0;
    assert(!msm_panel_recover(&kms, &conn, 7) && submitted == 2);
    assert(!kms.panel_recovery_commit && !staged && !dev.master_mutex && !dev.mode_config.mutex);
}
'''
        run_c(shim + function(path, 'msm_recovery_commit_idle') + dependency
              + function(path, 'msm_panel_recover') + test)

    def test_panel_recovery_defers_actual_prepared_fence(self):
        path = 'drivers/gpu/drm/msm/disp/dpu1/dpu_plane.c'
        shim = r'''
#include <assert.h>
#include <stdbool.h>
#define READ_ONCE(x) (x)
#define DPU_DEBUG_PLANE(plane, format, args...) ((void)(plane), (void)(args))
#define DPU_ERROR(...) ((void)0)
struct drm_framebuffer { struct { int id; } base; };
struct msm_kms { void *panel_recovery_commit; };
struct msm_drm_private { struct msm_kms *kms; };
struct drm_device { struct msm_drm_private *dev_private; };
struct drm_plane { struct drm_device *dev; };
struct drm_plane_state { struct drm_framebuffer *fb; void *state; bool *fence; };
struct dpu_plane { int unused; };
struct dpu_plane_state { bool needs_dirtyfb; };
static struct dpu_plane dpu;
static struct dpu_plane_state dpu_state;
static bool fence_signaled;
static int fence_error, pins;
#define to_dpu_plane(p) (&dpu)
#define to_dpu_plane_state(s) (&dpu_state)
static int drm_gem_plane_helper_prepare_fb(struct drm_plane *plane, struct drm_plane_state *state)
{ assert(!state->fence); state->fence = &fence_signaled; return fence_error; }
static bool dma_fence_is_signaled(bool *fence) { return *fence; }
static int msm_framebuffer_prepare(struct drm_framebuffer *fb, bool dirty)
{ assert(fb); pins++; return 0; }
'''
        test = r'''
int main(void)
{
    struct drm_framebuffer fb = {};
    struct drm_plane_state state = { .fb = &fb, .state = &fb };
    struct msm_kms kms = { .panel_recovery_commit = state.state };
    struct msm_drm_private priv = { .kms = &kms };
    struct drm_device dev = { .dev_private = &priv };
    struct drm_plane plane = { .dev = &dev };

    assert(dpu_plane_prepare_fb(&plane, &state) == -EBUSY && !pins);
    state.fence = NULL;
    fence_error = -ENOMEM;
    assert(dpu_plane_prepare_fb(&plane, &state) == -ENOMEM && !pins);
    state.fence = NULL;
    fence_error = 0;
    fence_signaled = true;
    assert(!dpu_plane_prepare_fb(&plane, &state) && pins == 1);
    state.fence = NULL;
    kms.panel_recovery_commit = NULL;
    fence_signaled = false;
    assert(!dpu_plane_prepare_fb(&plane, &state) && pins == 2);
}
'''
        run_c(shim + function(path, 'dpu_plane_prepare_fb') + test)



if __name__ == "__main__":
    unittest.main(verbosity=2)
