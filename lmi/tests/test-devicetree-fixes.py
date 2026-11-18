#!/usr/bin/env python3
"""Compile the lmi board and verify reserved memory and panel bindings."""

from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
import shutil
import subprocess
import importlib
import tempfile
import unittest

try:
    import dtschema
except ModuleNotFoundError:
    dtschema = None


run_command = importlib.import_module("test-rest-fixes").run_command

ROOT = Path(__file__).resolve().parents[2]
BOARD = ROOT / "arch/arm64/boot/dts/qcom/sm8250-xiaomi-lmi.dts"
BINDINGS = ROOT / "Documentation/devicetree/bindings"
REGIONS = {
    "xbl_aop_mem": ("memory@80700000", 0x80600000, 0x00260000),
    "adsp_mem": ("memory@8a100000", 0x8BB00000, 0x02500000),
    "spss_mem": ("memory@8be00000", 0x8E000000, 0x00100000),
    "cdsp_secure_heap": ("memory@8bf00000", 0x8E100000, 0x04600000),
}


class DevicetreeFixes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        for tool in ("cpp", "dtc", "fdtget"):
            if shutil.which(tool) is None:
                raise unittest.SkipTest(f"{tool} is required")
        cls.workspace = tempfile.TemporaryDirectory(prefix="lmi-dt-test-")
        cls.addClassCleanup(cls.workspace.cleanup)
        cls.source = BOARD.read_text()
        cls.dtb = cls.compile_board(cls.source, "board")

    @classmethod
    def compile_board(cls, source, name):
        preprocessed = run_command(
            ["cpp", "-nostdinc", "-undef", "-D__DTS__", "-x",
             "assembler-with-cpp", "-I", str(BOARD.parent),
             "-I", str(ROOT / "include"),
             "-I", str(ROOT / "scripts/dtc/include-prefixes"), "-"],
            input=source.encode(), capture_output=True, check=True,
        )
        output = Path(cls.workspace.name) / f"{name}.dtb"
        run_command(
            ["dtc", "-@", "-I", "dts", "-O", "dtb", "-o", str(output)],
            input=preprocessed.stdout, capture_output=True, check=True,
        )
        return output

    def get_property(self, dtb, node, name, kind="x"):
        result = run_command(
            ["fdtget", "-t", kind, str(dtb), node, name],
            capture_output=True, text=True, check=True,
        )
        if kind == "s":
            return result.stdout.strip()
        return [int(cell, 16) for cell in result.stdout.split()]

    def list_node(self, dtb, node, option):
        result = run_command(
            ["fdtget", option, str(dtb), node],
            capture_output=True, text=True, check=True,
        )
        return result.stdout.split()

    def symbol(self, dtb, label):
        return self.get_property(dtb, "/__symbols__", label, "s")

    def test_usb_connector_has_one_direct_hs_port(self):
        connector = self.symbol(self.dtb, "pm8150b_typec") + "/connector"
        hs_in = self.symbol(self.dtb, "pm8150b_hs_in")
        hs_out = self.symbol(self.dtb, "usb_1_dwc3_hs_out")
        self.assertEqual(self.list_node(self.dtb, connector, "-l"), ["port"])
        self.assertEqual(hs_in, connector + "/port/endpoint")
        self.assertEqual(self.get_property(self.dtb, hs_in, "remote-endpoint"),
                         self.get_property(self.dtb, hs_out, "phandle"))
        self.assertEqual(self.get_property(self.dtb, hs_out, "remote-endpoint"),
                         self.get_property(self.dtb, hs_in, "phandle"))

    def test_all_reserved_memory_unit_addresses(self):
        address_cells = self.get_property(self.dtb, "/reserved-memory", "#address-cells")[0]
        size_cells = self.get_property(self.dtb, "/reserved-memory", "#size-cells")[0]
        for name in self.list_node(self.dtb, "/reserved-memory", "-l"):
            with self.subTest(node=name):
                node = f"/reserved-memory/{name}"
                if "reg" not in self.list_node(self.dtb, node, "-p"):
                    continue
                cells = self.get_property(self.dtb, node, "reg")
                self.assertEqual(len(cells) % (address_cells + size_cells), 0)
                address = 0
                for cell in cells[:address_cells]:
                    address = (address << 32) | cell
                self.assertEqual(name.rsplit("@", 1)[-1], f"{address:x}")

    def test_relocated_regions_keep_labels_sizes_and_no_map(self):
        children = self.list_node(self.dtb, "/reserved-memory", "-l")
        for label, (old_name, address, size) in REGIONS.items():
            with self.subTest(label=label):
                node = self.symbol(self.dtb, label)
                self.assertEqual(node, f"/reserved-memory/memory@{address:x}")
                self.assertNotIn(old_name, children)
                self.assertEqual(self.get_property(self.dtb, node, "reg"),
                                 [0, address, 0, size])
                self.assertIn("no-map", self.list_node(self.dtb, node, "-p"))

    def test_adsp_memory_region_uses_redeclared_phandle(self):
        region = self.symbol(self.dtb, "adsp_mem")
        remoteproc = self.symbol(self.dtb, "adsp")
        self.assertEqual(self.get_property(self.dtb, remoteproc, "memory-region"),
                         self.get_property(self.dtb, region, "phandle"))

    def test_all_relocated_labels_resolve_for_consumers(self):
        references = " ".join(f"&{label}" for label in REGIONS)
        source = self.source + (
            f"\n/ {{ test-memory-consumer {{ memory-region = <{references}>; }}; }};\n"
        )
        dtb = self.compile_board(source, "consumers")
        expected = [self.get_property(dtb, self.symbol(dtb, label), "phandle")[0]
                    for label in REGIONS]
        self.assertEqual(self.get_property(dtb, "/test-memory-consumer", "memory-region"),
                         expected)

    @unittest.skipIf(dtschema is None, "dtschema is required for panel validation")
    def test_panel_rotation_schema(self):
        panel_schema = BINDINGS / "display/panel/samsung,ams667uu01.yaml"
        common_schema = BINDINGS / "display/panel/panel-common.yaml"
        validator = dtschema.DTValidator([str(panel_schema), str(common_schema)])
        panel_path = self.symbol(self.dtb, "panel_in").rsplit("/port/", 1)[0]
        cases = [(None, True), ("<0>", True), ("<90>", True), ("<180>", True),
                 ("<270>", True), ("<45>", False), ("<360>", False),
                 ("<0xffffffff>", False), ('"90"', False), ("<0 90>", False)]
        for index, (rotation, valid) in enumerate(cases):
            with self.subTest(rotation=rotation):
                source = self.source
                if rotation is not None:
                    source += f"\n&{{{panel_path}}} {{ rotation = {rotation}; }};\n"
                dtb = self.compile_board(source, f"rotation-{index}")
                diagnostics = StringIO()
                with redirect_stderr(diagnostics):
                    panel = validator.decode_dtb(dtb.read_bytes())[0]
                for component in panel_path.strip("/").split("/"):
                    panel = panel[component]
                errors = list(validator.iter_errors(panel, filter=["samsung,ams667uu01"]))
                self.assertEqual(not errors, valid, "\n".join(str(error) for error in errors))
                if valid:
                    self.assertEqual(diagnostics.getvalue(), "")
                else:
                    self.assertTrue(any("rotation" in str(error) for error in errors))


if __name__ == "__main__":
    unittest.main(verbosity=2)
