"""Tests for the logo-forge scripts. Run: python -I -m unittest discover -s scripts"""

import contextlib
import io
import json
import os
import struct
import subprocess
import sys
import tempfile
import unittest
import zlib
from contextlib import redirect_stdout
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import lf_color
import lf_common as lc
import lf_export
import lf_slop

GOOD_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100">'
    '<circle cx="50" cy="50" r="40" fill="#111111"/></svg>'
)


def make_png(width, height, color_type=6, bit_depth=8, pixel=(0, 0, 0, 255), filt=0, rows=None):
    """rows: optional sequence of per-row pixels, repeated to fill the height
    in equal bands (e.g. two entries = top half / bottom half)."""
    channels = {0: 1, 2: 3, 4: 2, 6: 4}.get(color_type, 1)
    bands = rows or (pixel,)
    raw = b""
    for y in range(height):
        px = bands[y * len(bands) // height]
        raw += bytes([filt]) + bytes(px[:channels]) * width

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    ihdr = struct.pack(">IIBBBBB", width, height, bit_depth, color_type, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw))
            + chunk(b"IEND", b""))


class TmpDirCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = self._tmp.name

    @staticmethod
    def read_bytes(path):
        with open(path, "rb") as f:
            return f.read()

    def write(self, name, data):
        path = os.path.join(self.tmp, name)
        mode = "wb" if isinstance(data, bytes) else "w"
        with open(path, mode) as f:
            f.write(data)
        return path


class SpecParsingTests(TmpDirCase):
    def test_parses_scalars_lists_and_comments(self):
        path = self.write("s.md", '# x\n```yaml\nmax_colors: 3  # cap\nname: "Acme"\nflag: true\n'
                                  'ratio: 1.5\nlocked_palette: ["#111111", "#E8542F"]\nempty: []\n```\n')
        spec = lc.parse_brand_spec(path)
        self.assertEqual(spec["max_colors"], 3)
        self.assertEqual(spec["name"], "Acme")
        self.assertIs(spec["flag"], True)
        self.assertEqual(spec["ratio"], 1.5)
        self.assertEqual(spec["locked_palette"], ["#111111", "#E8542F"])
        self.assertEqual(spec["empty"], [])

    def test_missing_file_or_block_gives_empty(self):
        self.assertEqual(lc.parse_brand_spec(os.path.join(self.tmp, "nope.md")), {})
        self.assertEqual(lc.parse_brand_spec(self.write("n.md", "no block here")), {})

    def test_bad_json_list_kept_as_string(self):
        path = self.write("b.md", "```yaml\nx: [not json\n```\n")
        self.assertEqual(lc.parse_brand_spec(path)["x"], "[not json")


class ColorHelperTests(unittest.TestCase):
    def test_normalize(self):
        self.assertEqual(lc.normalize_hex_color("#abc"), "#AABBCC")
        self.assertEqual(lc.normalize_hex_color(" #a1b2c3 "), "#A1B2C3")
        for bad in ("none", "red", "#12", "#GGGGGG", "url(#g)", "rgb(1,2,3)", "currentColor"):
            self.assertIsNone(lc.normalize_hex_color(bad))

    def test_distance_and_extract(self):
        self.assertEqual(lc.color_distance("#000000", "#000000"), 0)
        self.assertAlmostEqual(lc.color_distance("#000000", "#FFFFFF"), 441.67, places=1)
        svg = '<path fill="#111" stroke=\'#222222\' style="fill:#333333"/><style>.a{stroke:#444}</style>'
        self.assertEqual(lc.extract_flat_colors(svg), {"#111111", "#222222", "#333333", "#444444"})


class PaletteCheckTests(unittest.TestCase):
    def test_within_cap_passes(self):
        _, v = lf_color.check_palette(GOOD_SVG, {})
        self.assertEqual(v, [])

    def test_too_many_colors_fails(self):
        svg = '<g fill="#111111"/><g fill="#222222"/><g fill="#333333"/>'
        _, v = lf_color.check_palette(svg, {"max_colors": 2})
        self.assertEqual(v[0]["code"], "too-many-colors")

    def test_off_palette_fails_and_tolerance_passes(self):
        spec = {"locked_palette": ["#111111"]}
        _, v = lf_color.check_palette('<g fill="#121212"/>', spec)
        self.assertEqual(v, [])
        _, v = lf_color.check_palette('<g fill="#FF0000"/>', spec)
        self.assertEqual(v[0]["code"], "off-palette-color")


class SlopCheckTests(TmpDirCase):
    def codes(self, svg, name="mark.svg", spec=None):
        return {v["code"] for v in lf_slop.check_file(self.write(name, svg), spec or {})}

    def test_clean_svg_has_no_violations(self):
        self.assertEqual(self.codes(GOOD_SVG), set())

    def test_no_viewbox_and_raster_and_external(self):
        self.assertIn("no-viewbox", self.codes("<svg><rect/></svg>"))
        self.assertIn("raster-embed", self.codes('<svg viewBox="0 0 1 1"><image href="a.png"/></svg>'))
        self.assertIn("raster-href", self.codes('<svg viewBox="0 0 1 1"><use href="a.png"/></svg>'))
        self.assertIn("external-href", self.codes('<svg viewBox="0 0 1 1"><use href="https://x.test/a"/></svg>'))
        self.assertIn("external-import", self.codes('<svg viewBox="0 0 1 1"><style>@import url(a.css);</style></svg>'))
        self.assertIn("external-url", self.codes('<svg viewBox="0 0 1 1"><g fill="url(https://x.test/a)"/></svg>'))

    def test_gradient_cliche_levels(self):
        base = '<svg viewBox="0 0 1 1"><linearGradient id="g"/><circle r="1"/>{}</svg>'
        self.assertIn("possible-gradient-cliche", self.codes(base.format("")))
        rot = '<g transform="rotate(10)"/>' * 3
        self.assertIn("gradient-blob-cliche", self.codes(base.format(rot)))

    def test_doodle_wordmark_exempt_and_stroke_widths(self):
        many = '<svg viewBox="0 0 1 1">' + "<path/>" * 41 + "</svg>"
        self.assertIn("high-shape-count", self.codes(many))
        self.assertNotIn("high-shape-count", self.codes(many, name="wordmark.svg"))
        widths = '<svg viewBox="0 0 1 1"><path stroke-width="1"/><path stroke-width="2"/><path stroke-width="3"/></svg>'
        self.assertIn("inconsistent-stroke-widths", self.codes(widths))

    def test_non_square_font_and_banned_motif(self):
        self.assertIn("non-square-icon", self.codes('<svg viewBox="0 0 300 100"/>'))
        font = '<svg viewBox="0 0 1 1"><text font-family="Inter, sans-serif"/></svg>'
        self.assertIn("overused-font", self.codes(font))
        self.assertIn("project-banned-motif", self.codes(GOOD_SVG, spec={"banned_motifs": ["circle"]}))

    def test_inline_script_warns_only_without_external_src(self):
        self.assertIn("inline-script", self.codes('<svg viewBox="0 0 1 1"><script>1</script></svg>'))


class RunCli(TmpDirCase):
    def run_cli(self, script, *args):
        proc = subprocess.run([sys.executable, os.path.join(HERE, script), *args],
                              capture_output=True, text=True, cwd=self.tmp, check=False)
        return proc.returncode, proc.stdout

    def test_slop_cli_exit_codes(self):
        good = self.write("good.svg", GOOD_SVG)
        bad = self.write("bad.svg", "<svg><rect/></svg>")
        self.assertEqual(self.run_cli("lf_slop.py", good)[0], 0)
        code, out = self.run_cli("lf_slop.py", good, bad)
        self.assertEqual(code, 1)
        self.assertIn("no-viewbox", out)

    def test_color_cli_exit_codes(self):
        good = self.write("good.svg", GOOD_SVG)
        bad = self.write("bad.svg", '<g fill="#111111"/><g fill="#222222"/><g fill="#333333"/>')
        self.assertEqual(self.run_cli("lf_color.py", good)[0], 0)
        self.assertEqual(self.run_cli("lf_color.py", bad)[0], 1)


class PngAndIcoTests(TmpDirCase):
    def test_decode_rgba_and_filters(self):
        w, h, ch, px = lc.decode_png_8bit(self.write("a.png", make_png(2, 2)))
        self.assertEqual((w, h, ch, len(px)), (2, 2, 4, 16))
        for filt in (1, 2, 3, 4):
            self.assertEqual(lc.decode_png_8bit(self.write(f"f{filt}.png", make_png(3, 2, filt=filt)))[0], 3)

    def test_decode_rejects_bad_input(self):
        with self.assertRaises(lc.PngDecodeError):
            lc.decode_png_8bit(self.write("x.png", b"not a png"))
        with self.assertRaises(lc.PngDecodeError):
            lc.decode_png_8bit(self.write("d.png", make_png(1, 1, bit_depth=16)))
        with self.assertRaises(lc.PngDecodeError):
            lc.decode_png_8bit(self.write("c.png", make_png(1, 1, color_type=3)))
        with self.assertRaises(lc.PngDecodeError):
            lc.decode_png_8bit(self.write("h.png", b"\x89PNG\r\n\x1a\n"))

    def test_pack_ico_structure(self):
        p16 = self.write("16.png", make_png(16, 16))
        p32 = self.write("32.png", make_png(32, 32))
        out = os.path.join(self.tmp, "f.ico")
        lc.pack_ico({32: p32, 16: p16}, out)
        data = self.read_bytes(out)
        self.assertEqual(struct.unpack("<HHH", data[:6]), (0, 1, 2))
        w, h, _, _, _, bpp, size, offset = struct.unpack("<4B2H2I", data[6:22])
        self.assertEqual((w, h, bpp), (16, 16, 32))  # sorted by size
        self.assertEqual(data[offset:offset + size], self.read_bytes(p16))

    def test_pack_ico_256_encoded_as_zero(self):
        p = self.write("256.png", make_png(1, 1))
        out = os.path.join(self.tmp, "g.ico")
        lc.pack_ico({256: p}, out)
        self.assertEqual(self.read_bytes(out)[6:8], b"\x00\x00")


class RunToolTests(TmpDirCase):
    def setUp(self):
        super().setUp()
        self.svg = self.write("in.svg", GOOD_SVG)
        self.out = os.path.join(self.tmp, "out.png")

    def test_unlisted_tool_refused_without_launching(self):
        with mock.patch.object(subprocess, "run") as run:
            for name in ("rm", "sh"):
                with self.assertRaises(lc.ToolError):
                    lc.run_tool(name, ["-c", "echo"])
            run.assert_not_called()

    def test_missing_tool(self):
        with mock.patch.object(lc.shutil, "which", return_value=None), self.assertRaises(lc.ToolError):
            lc.run_tool("svgo", [])

    def test_call_shape_is_safe(self):
        with mock.patch.object(lc.shutil, "which", return_value="/opt/x/svgo"), \
                mock.patch.object(subprocess, "run") as run:
            lc.run_tool("svgo", ["-i", "a"])
        argv = run.call_args.args[0]
        kwargs = run.call_args.kwargs
        self.assertEqual(argv, ["/opt/x/svgo", "-i", "a"])
        self.assertIs(kwargs["shell"], False)
        self.assertEqual(kwargs["timeout"], lc.TOOL_TIMEOUT_SECONDS)
        self.assertIs(kwargs["stdin"], subprocess.DEVNULL)
        self.assertIs(kwargs["check"], True)

    def test_failure_timeout_and_oserror_become_toolerror(self):
        err = subprocess.CalledProcessError(2, "x", stderr=b"boom")
        for exc in (err, subprocess.TimeoutExpired("x", 1), OSError("nope")):
            with mock.patch.object(lc.shutil, "which", return_value="/x/svgo"), \
                    mock.patch.object(subprocess, "run", side_effect=exc), \
                    self.assertRaises(lc.ToolError) as cm:
                lc.run_tool("svgo", [])
            if exc is err:
                self.assertEqual(cm.exception.stderr, b"boom")

    def test_path_and_size_validation(self):
        bad_sizes = (0, -1, lc.MAX_RASTER_SIZE + 1, "16", 16.0, True, None)
        for bad in bad_sizes:
            with self.assertRaises(lc.ToolError):
                lc._checked_size(bad)
        self.assertEqual(lc._checked_size(1), 1)
        self.assertEqual(lc._checked_size(lc.MAX_RASTER_SIZE), lc.MAX_RASTER_SIZE)
        with self.assertRaises(lc.ToolError):
            lc._checked_path(self.svg + "\x00.svg", False, ".svg")
        with self.assertRaises(lc.ToolError):
            lc._checked_path(os.path.join(self.tmp, "missing.svg"), True, ".svg")
        with self.assertRaises(lc.ToolError):
            lc._checked_path(self.out, False, ".svg")  # wrong suffix
        with self.assertRaises(lc.ToolError):
            lc._checked_path(123, False, ".svg")

    def test_option_like_filename_becomes_absolute(self):
        cwd = os.getcwd()
        os.chdir(self.tmp)
        self.addCleanup(os.chdir, cwd)
        self.write("-evil.svg", GOOD_SVG)
        self.assertTrue(os.path.isabs(lc._checked_path("-evil.svg", True, ".svg")))
        self.assertFalse(lc._checked_path("-evil.svg", True, ".svg").startswith("-"))

    def test_rasterizer_argument_lists(self):
        expected = {
            "rsvg-convert": (["-w", "32", "-h", "32", "--output", "/o.png", "/a.svg"], "/a.svg", "/o.png"),
            "resvg": (["--width", "32", "--height", "32", "/a.svg", "/o.png"], "/a.svg", "/o.png"),
            "inkscape": (["/a.svg", "--export-width=32", "--export-height=32", "--export-filename=/o.png"],
                         "/a.svg", "--export-filename=/o.png"),
            "magick": (["-background", "none", "/a.svg", "-resize", "32x32", "/o.png"], "/a.svg", "/o.png"),
            "convert": (["-background", "none", "/a.svg", "-resize", "32x32", "/o.png"], "/a.svg", "/o.png"),
        }
        for name, (want, src, dst) in expected.items():
            args = lc._rasterizer_args(name, "/a.svg", 32, "/o.png")
            self.assertEqual(args, want, name)
            self.assertIn(src, args)
            self.assertIn(dst, args)

    def env(self, windows, which):
        """Patch the platform flag and PATH lookup; `which` is a name->path dict or a path string."""
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(mock.patch.object(lc, "_is_windows", return_value=windows))
        lookup = which.get if isinstance(which, dict) else (lambda name: which)
        stack.enter_context(mock.patch.object(lc.shutil, "which", side_effect=lookup))
        return stack

    def test_batch_launchers_refused_on_windows(self):
        for exe in ("C:/x/svgo.CMD", "C:/x/svgo.bat", "C:/x/svgo.Cmd"):
            with self.env(True, exe), mock.patch.object(subprocess, "run") as run:
                with self.assertRaises(lc.ToolError):
                    lc.run_tool("svgo", ["-i", "C:/work/a&calc&.svg"])
                run.assert_not_called()

    def test_exe_and_non_windows_batch_names_allowed(self):
        with self.env(True, "C:/x/svgo.exe"), mock.patch.object(subprocess, "run") as run:
            lc.run_tool("svgo", [])
            run.assert_called_once()
        with self.env(False, "/x/svgo.cmd"), mock.patch.object(subprocess, "run") as run:
            lc.run_tool("svgo", [])
            run.assert_called_once()

    def test_convert_skipped_on_windows_only(self):
        with self.env(True, {"convert": "C:/Windows/System32/convert.exe"}):
            self.assertEqual(lc.find_rasterizer(), (None, None))
            with mock.patch.object(subprocess, "run") as run:
                with self.assertRaises(lc.ToolError):
                    lc.run_tool("convert", [])
                run.assert_not_called()
        with self.env(False, {"convert": "/usr/bin/convert"}):
            self.assertEqual(lc.find_rasterizer()[0], "convert")

    def test_find_rasterizer_skips_batch_launchers_on_windows(self):
        paths = {"rsvg-convert": "C:/x/rsvg-convert.CMD", "resvg": "C:/x/resvg.bat", "inkscape": "C:/x/inkscape.exe"}
        with self.env(True, paths):
            self.assertEqual(lc.find_rasterizer()[0], "inkscape")
        with self.env(True, {"rsvg-convert": "C:/x/rsvg-convert.cmd"}):
            self.assertEqual(lc.find_rasterizer(), (None, None))
        with self.env(False, {"rsvg-convert": "/x/rsvg-convert.cmd"}):
            self.assertEqual(lc.find_rasterizer()[0], "rsvg-convert")

    def test_timeouts_per_tool(self):
        self.assertEqual(lc.TOOL_TIMEOUT_SECONDS, 60)
        self.assertEqual(lc.INKSCAPE_TIMEOUT_SECONDS, 180)
        for name, want in (("inkscape", 180), ("resvg", 60), ("svgo", 60)):
            with self.env(False, "/x/" + name), mock.patch.object(subprocess, "run") as run:
                lc.run_tool(name, [])
                self.assertEqual(run.call_args.kwargs["timeout"], want)

    def test_timeout_message_uses_actual_limit(self):
        expired = subprocess.TimeoutExpired("x", 1)
        self.env(False, "/x/inkscape")
        with mock.patch.object(subprocess, "run", side_effect=expired), self.assertRaises(lc.ToolError) as cm:
            lc.run_tool("inkscape", [])
        self.assertIn("180s", str(cm.exception))

    def test_optimize_with_svgo_validates_paths(self):
        out = os.path.join(self.tmp, "o.svg")
        with mock.patch.object(lc, "run_tool") as run:
            lc.optimize_with_svgo(self.svg, out)
            self.assertEqual(run.call_args.args, ("svgo", ["-i", os.path.abspath(self.svg), "-o", os.path.abspath(out)]))
            for src, dst in ((os.path.join(self.tmp, "none.svg"), out), (self.write("a.txt", "x"), out),
                             (self.svg, os.path.join(self.tmp, "o.png")), (self.svg, 5)):
                with self.assertRaises(lc.ToolError):
                    lc.optimize_with_svgo(src, dst)
            self.assertEqual(run.call_count, 1)

    def test_find_rasterizer_preference_and_invoke(self):
        def which(name):
            return "/bin/" + name if name in ("resvg", "inkscape") else None

        with mock.patch.object(lc.shutil, "which", side_effect=which):
            name, invoke = lc.find_rasterizer()
            self.assertEqual(name, "resvg")
            with mock.patch.object(subprocess, "run") as run:
                invoke(self.svg, 64, self.out)
            self.assertEqual(run.call_args.args[0][0], "/bin/resvg")
            with self.assertRaises(lc.ToolError):
                invoke(self.svg, 0, self.out)
            with self.assertRaises(lc.ToolError):
                invoke(os.path.join(self.tmp, "none.svg"), 16, self.out)

    def test_find_rasterizer_none(self):
        with mock.patch.object(lc.shutil, "which", return_value=None):
            self.assertEqual(lc.find_rasterizer(), (None, None))


class ExportTests(TmpDirCase):
    def run_main(self, *args):
        buf = io.StringIO()
        with mock.patch.object(sys, "argv", ["lf_export.py", *args]), redirect_stdout(buf):
            lf_export.main()
        return json.loads(buf.getvalue())

    def test_non_svg_source_rejected(self):
        src = self.write("m.png", "x")
        outdir = os.path.join(self.tmp, "out")
        argv = ["lf_export.py", src, "--outdir", outdir]
        with mock.patch.object(sys, "argv", argv), self.assertRaises(SystemExit) as cm:
            lf_export.main()
        self.assertIn(".svg", str(cm.exception.code))
        self.assertFalse(os.path.exists(outdir))

    def test_naive_minify(self):
        out = lf_export.naive_minify_svg("<!-- c --><svg>\n  <g/>\n</svg>\n")
        self.assertEqual(out, "<svg><g/></svg>")

    def test_export_without_rasterizer_reports_skips(self):
        svg = self.write("m.svg", GOOD_SVG)
        outdir = os.path.join(self.tmp, "out")
        with mock.patch.object(lc.shutil, "which", return_value=None), \
                mock.patch.object(lf_export.shutil, "which", return_value=None):
            summary = self.run_main(svg, "--outdir", outdir)
        steps = {s["step"]: s for s in summary["steps"]}
        self.assertTrue(steps["optimize-svg"]["ran"])
        self.assertFalse(steps["rasterize"]["ran"])
        self.assertFalse(steps["favicon-ico"]["ran"])
        self.assertFalse(steps["ios-icon-set"]["ran"])
        self.assertTrue(os.path.isfile(os.path.join(outdir, "source-optimized.svg")))

    def test_export_with_fake_rasterizer_builds_full_set(self):
        svg = self.write("m.svg", GOOD_SVG)
        outdir = os.path.join(self.tmp, "out")
        png = make_png(4, 4)

        def fake_invoke(svg_path, size, out_path):
            with open(out_path, "wb") as f:
                f.write(png)

        with mock.patch.object(lf_export.shutil, "which", return_value=None), \
                mock.patch.object(lc, "find_rasterizer", return_value=("fake", fake_invoke)):
            summary = self.run_main(svg, "--outdir", outdir)
        steps = {s["step"]: s for s in summary["steps"]}
        self.assertTrue(steps["favicon-ico"]["ran"])
        self.assertTrue(os.path.isfile(os.path.join(outdir, "favicon.ico")))
        self.assertTrue(os.path.isfile(os.path.join(outdir, "ios", "icon-1024.png")))
        self.assertEqual(steps["social-icon-set"]["sizes_staged"], [512])

    def test_export_records_failed_sizes(self):
        svg = self.write("m.svg", GOOD_SVG)
        outdir = os.path.join(self.tmp, "out")

        def failing(svg_path, size, out_path):
            raise lc.ToolError("failed", b"bad input")

        with mock.patch.object(lf_export.shutil, "which", return_value=None), \
                mock.patch.object(lc, "find_rasterizer", return_value=("fake", failing)):
            summary = self.run_main(svg, "--outdir", outdir)
        raster = next(s for s in summary["steps"] if s["step"] == "rasterize")
        self.assertEqual(raster["sizes_generated"], [])
        self.assertEqual(raster["sizes_failed"][0]["error"], "bad input")

    def test_svgo_failure_falls_back_to_naive(self):
        svg = self.write("m.svg", "<!-- c --><svg viewBox='0 0 1 1'> <g/> </svg>")
        out = os.path.join(self.tmp, "o.svg")
        with mock.patch.object(lf_export.shutil, "which", return_value="/x/svgo"), \
                mock.patch.object(lc, "optimize_with_svgo", side_effect=lc.ToolError("x")):
            method = lf_export.optimize_svg(svg, out)
        self.assertIn("naive", method)
        self.assertNotIn("<!--", self.read_bytes(out).decode())

    def test_svgo_success_reported(self):
        svg = self.write("m.svg", GOOD_SVG)
        with mock.patch.object(lf_export.shutil, "which", return_value="/x/svgo"), \
                mock.patch.object(lc, "optimize_with_svgo"):
            self.assertEqual(lf_export.optimize_svg(svg, os.path.join(self.tmp, "o.svg")), "svgo")


class LegibilityTests(TmpDirCase):
    def check(self, png_bytes, tool=("fake",)):
        svg = self.write("m.svg", GOOD_SVG)

        def invoke(svg_path, size, out_path):
            with open(out_path, "wb") as f:
                f.write(png_bytes)

        with mock.patch.object(lc, "find_rasterizer", return_value=(tool[0], invoke)):
            return lf_color.legibility_check(svg)

    def test_no_rasterizer_reports_not_run(self):
        with mock.patch.object(lc, "find_rasterizer", return_value=(None, None)):
            self.assertFalse(lf_color.legibility_check("x.svg")["ran"])

    def test_empty_solid_and_midrange(self):
        self.assertEqual(self.check(make_png(8, 8, pixel=(0, 0, 0, 0)))["severity"], "fail")
        self.assertEqual(self.check(make_png(8, 8, pixel=(0, 0, 0, 255)))["severity"], "warn")
        half = make_png(8, 8, pixel=(0, 0, 0, 255), rows=((0, 0, 0, 255), (0, 0, 0, 0)))
        res = self.check(half)
        self.assertEqual(res["severity"], "pass")
        self.assertEqual(res["ink_coverage"], 0.5)

    def test_tool_failure_and_undecodable_output(self):
        svg = self.write("m.svg", GOOD_SVG)

        def failing(svg_path, size, out_path):
            raise lc.ToolError("x", b"stderr text")

        with mock.patch.object(lc, "find_rasterizer", return_value=("fake", failing)):
            res = lf_color.legibility_check(svg)
        self.assertFalse(res["ran"])
        self.assertIn("stderr text", res["reason"])
        self.assertFalse(self.check(b"garbage")["ran"])


if __name__ == "__main__":
    unittest.main()
