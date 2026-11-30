#!/usr/bin/env python3
"""Serve visual QC reports and combine their CSV sheets.

This module uses only the Python standard library and can run directly in an
activated Conda environment. Import visual_qc or combine_qc to use the same
operations from Python, or run this script with either name as a subcommand.
"""

import argparse
import csv
from functools import partial
from glob import glob
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import posixpath
import shutil
from urllib.parse import parse_qs, quote, unquote, urlsplit
import webbrowser


QC_COLUMNS = ["dataset", "subjectID", "figure_name", "qc", "reason", "comment", "outlier"]
UNREVIEWED_STATUS = "Unreviewed"
ASSET_ENDPOINT = "/__visual_qc_asset__"
IMAGE_EXTENSIONS = {
    ".gif",
    ".jpeg",
    ".jpg",
    ".png",
    ".svg",
    ".tif",
    ".tiff",
    ".webp",
}
SERVER_BRIDGE_MARKER = "visual-qc-server-bridge"
SERVER_BRIDGE_SCRIPT = r"""
<script id="visual-qc-server-bridge">
(function () {
    "use strict";

    function isServerPage() {
        return window.location.protocol === "http:" || window.location.protocol === "https:";
    }

    let originalConsoleInfo = console.info.bind(console);
    console.info = function (...args) {
        if (
            args.length > 0 &&
            String(args[0]).startsWith("Loaded QC state from ")
        ) {
            return;
        }
        originalConsoleInfo(...args);
    };

    function shouldProxyAsset(assetPath) {
        if (!assetPath || assetPath.startsWith("__ASSET_ENDPOINT__")) return false;
        if (/^(https?:|data:|blob:)/i.test(assetPath)) return false;
        return true;
    }

    function proxiedAssetURL(assetPath) {
        let params = new URLSearchParams({
            page: window.location.pathname,
            path: assetPath
        });
        return "__ASSET_ENDPOINT__?" + params.toString();
    }

    function rewriteImageSource(img) {
        if (!img) return;

        let dataSrc = img.getAttribute("data-src");
        if (shouldProxyAsset(dataSrc)) {
            img.setAttribute("data-src", proxiedAssetURL(dataSrc));
        }

        let src = img.getAttribute("src");
        if (shouldProxyAsset(src)) {
            img.setAttribute("src", proxiedAssetURL(src));
        }
    }

    function rewriteImageSources(root=document) {
        for (let img of root.querySelectorAll("img[data-src], img[src]")) {
            rewriteImageSource(img);
        }
    }

    async function loadQCFromServer() {
        if (!isServerPage()) return false;

        let csvPath = getVisualQCCSVPath();
        try {
            showRequiredCSVPrompt("Loading QC CSV from local server...");
            let response = await fetch(csvPath, { cache: "no-store" });
            if (!response.ok) {
                throw new Error(`HTTP ${response.status} while loading ${csvPath}`);
            }

            let csvText = await response.text();
            let rows = parseCSV(csvText);
            let validationError = validateFullCSVRows(rows, csvPath);
            if (validationError) {
                showRequiredCSVPrompt(validationError);
                setQCControlsEnabled(false);
                return false;
            }

            qcCSVFileHandle = null;
            setFullCSVRows(normalizeCSVRows(rows));
            hasLoadedQCCSV = true;
            applyProgressRowsFromCSV(qcCSVRows, csvPath, true);
            applyDatasetCommentFromRows(qcCSVRows);
            setQCControlsEnabled(true);
            hideRequiredCSVPrompt();
            setDirty(false);
            return true;
        } catch (err) {
            console.warn("Could not load QC CSV from the local server.", err);
            showRequiredCSVPrompt(`Could not load ${csvPath}: ${err.message}`);
            setQCControlsEnabled(false);
            return false;
        }
    }

    async function saveQCToServer() {
        if (!isServerPage()) return false;

        let csvPath = getVisualQCCSVPath();
        try {
            if (!hasLoadedQCCSV) {
                let loaded = await loadQCFromServer();
                if (!loaded) return false;
            }

            let response = await fetch(csvPath, {
                method: "PUT",
                headers: { "Content-Type": "text/csv;charset=utf-8" },
                body: buildCSVContent()
            });
            if (!response.ok) {
                throw new Error(`HTTP ${response.status} while saving ${csvPath}`);
            }

            setDirty(false);
            alert(`QC saved successfully: ${csvPath}`);
            return true;
        } catch (err) {
            console.warn("Could not save QC CSV to the local server.", err);
            alert(`Could not save ${csvPath}: ${err.message}`);
            return false;
        }
    }

    let pickerLoadRequiredQCCSV = window.loadRequiredQCCSV;
    window.loadRequiredQCCSV = async function () {
        if (await loadQCFromServer()) return true;
        if (!pickerLoadRequiredQCCSV) return false;
        return await pickerLoadRequiredQCCSV();
    };

    window.saveCSV = saveQCToServer;

    let originalQueueImageLoad = window.queueImageLoad;
    if (originalQueueImageLoad) {
        window.queueImageLoad = function (img) {
            rewriteImageSource(img);
            return originalQueueImageLoad(img);
        };
    }

    let originalInitLazyImages = window.initLazyImages;
    if (originalInitLazyImages) {
        window.initLazyImages = function (root=document) {
            rewriteImageSources(root);
            return originalInitLazyImages(root);
        };
    }

    let originalOnload = window.onload;
    window.onload = async function (event) {
        if (originalOnload) {
            await originalOnload.call(window, event);
        }
        rewriteImageSources();
        await loadQCFromServer();
    };
}());
</script>
""".replace("__ASSET_ENDPOINT__", ASSET_ENDPOINT)


def inject_server_bridge(html_text):
    if SERVER_BRIDGE_MARKER in html_text:
        return html_text
    if (
        'name="qc-csv-path"' not in html_text
        and "name='qc-csv-path'" not in html_text
    ):
        return html_text

    body_close = html_text.lower().rfind("</body>")
    if body_close >= 0:
        return (
            html_text[:body_close]
            + SERVER_BRIDGE_SCRIPT
            + "\n"
            + html_text[body_close:]
        )
    return html_text + "\n" + SERVER_BRIDGE_SCRIPT


def is_relative_to(path, root):
    return path == root or root in path.parents


def build_asset_index(search_root):
    asset_index = {}
    if not search_root.is_dir():
        return asset_index

    for root, _, filenames in os.walk(search_root, onerror=lambda _: None):
        root_path = Path(root)
        for filename in filenames:
            path = root_path / filename
            if path.suffix.lower() not in IMAGE_EXTENSIONS:
                continue
            asset_index.setdefault(path.name, []).append(path.resolve())

    for paths in asset_index.values():
        paths.sort()
    return asset_index


class VisualQCRequestHandler(SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def _local_path(self, url_path=None):
        if url_path is None:
            url_path = urlsplit(self.path).path
        url_path = unquote(url_path)
        url_path = posixpath.normpath(url_path)
        url_path = url_path.lstrip("/")
        local_path = Path(self.directory, url_path).resolve()
        root = Path(self.directory).resolve()

        if not is_relative_to(local_path, root):
            return None
        return local_path

    def _find_asset_by_basename(self, filename, page_dir):
        if not filename:
            return None

        if self.server.asset_index is None:
            self.server.asset_index = build_asset_index(self.server.asset_search_root)

        matches = self.server.asset_index.get(filename, [])
        if not matches:
            return None

        return min(
            matches,
            key=lambda path: (path.parent != page_dir, len(path.parts), str(path)),
        )

    def _asset_path(self):
        query = parse_qs(urlsplit(self.path).query)
        asset_ref = query.get("path", [""])[0]
        page_ref = query.get("page", [""])[0]
        if not asset_ref:
            return None

        page_path = self._local_path(page_ref) if page_ref else None
        page_dir = (
            page_path.parent
            if page_path and page_path.exists()
            else Path(self.directory)
        )
        parsed_asset = urlsplit(asset_ref)
        if parsed_asset.scheme in {"http", "https", "data", "blob"}:
            return None

        if parsed_asset.scheme == "file":
            asset_ref = unquote(parsed_asset.path)
        asset_path = Path(asset_ref).expanduser()

        candidates = []
        if asset_path.is_absolute():
            candidates.append(asset_path.resolve())
            candidates.append(Path(self.directory, asset_ref.lstrip("/")).resolve())
        else:
            candidates.append((page_dir / asset_ref).resolve())
            candidates.append((Path(self.directory) / asset_ref).resolve())

        for candidate in candidates:
            if candidate.is_file():
                return candidate

        return self._find_asset_by_basename(Path(asset_ref).name, page_dir)

    def _send_local_file(self, local_path):
        try:
            file_size = local_path.stat().st_size
            handle = local_path.open("rb")
        except OSError:
            self.send_error(404, "File not found")
            return

        with handle:
            self.send_response(200)
            self.send_header("Content-Type", self.guess_type(str(local_path)))
            self.send_header("Content-Length", str(file_size))
            self.send_header(
                "Last-Modified",
                self.date_time_string(local_path.stat().st_mtime),
            )
            self.end_headers()
            shutil.copyfileobj(handle, self.wfile)

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def do_GET(self):
        if urlsplit(self.path).path == ASSET_ENDPOINT:
            local_path = self._asset_path()
            if local_path and local_path.is_file():
                self._send_local_file(local_path)
                return
            self.send_error(404, "Visual QC asset not found")
            return

        local_path = self._local_path()
        if (
            local_path
            and local_path.is_file()
            and local_path.suffix.lower() in {".html", ".htm"}
        ):
            try:
                html_text = local_path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                return super().do_GET()

            html_text = inject_server_bridge(html_text)
            html_bytes = html_text.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html_bytes)))
            self.send_header(
                "Last-Modified",
                self.date_time_string(local_path.stat().st_mtime),
            )
            self.end_headers()
            self.wfile.write(html_bytes)
            return

        super().do_GET()

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Allow", "GET, HEAD, PUT, OPTIONS")
        self.end_headers()

    def do_PUT(self):
        local_path = self._local_path()
        if local_path is None:
            self.send_error(403, "Path is outside the visual QC directory")
            return
        if local_path.suffix.lower() != ".csv":
            self.send_error(415, "Only CSV files can be saved")
            return

        try:
            content_length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self.send_error(411, "Content-Length header is required")
            return

        local_path.parent.mkdir(parents=True, exist_ok=True)
        local_path.write_bytes(self.rfile.read(content_length))
        self.send_response(204)
        self.end_headers()


def find_start_html(input_dir, start=None):
    html_files = sorted(input_dir.glob("*.html"))
    if not html_files:
        html_files = sorted(input_dir.rglob("*.html"))
    if not html_files:
        return None

    if start:
        start_lower = start.lower()
        html_files = [
            html_file
            for html_file in html_files
            if start_lower in html_file.name.lower()
        ]
        if not html_files:
            raise ValueError(
                f"No HTML filename contains the substring: {start}"
            )

    for html_file in html_files:
        try:
            html_text = html_file.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        if 'name="qc-csv-path"' in html_text or "name='qc-csv-path'" in html_text:
            return html_file

    return html_files[0]


def make_visual_qc_server(input_dir):
    input_path = Path(input_dir).expanduser().resolve()
    if not input_path.is_dir():
        raise ValueError(f"Input directory does not exist: {input_path}")

    handler = partial(VisualQCRequestHandler, directory=str(input_path))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    server.asset_search_root = input_path.parent
    server.asset_index = None
    return server


def visual_qc(input_dir, start=None):
    """Open QC HTML reports and serve their CSV sheets until interrupted.

    Args:
        input_dir: Directory containing visual QC HTML reports and CSV sheets.
        start: Optional case-insensitive substring of the first HTML filename.

    The server binds to localhost on an available port. Press Ctrl+C to stop it.
    """
    input_path = Path(input_dir).expanduser().resolve()
    start_html = find_start_html(input_path, start=start)
    server = make_visual_qc_server(input_path)
    host, port = server.server_address
    start_path = "/"

    if start_html:
        relative_start = start_html.relative_to(input_path).as_posix()
        start_path = "/" + quote(relative_start)

    url = f"http://{host}:{port}{start_path}"
    print(f"Serving visual QC files from: {input_path}")
    print(f"Open: {url}")
    webbrowser.open(url)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping visual QC server.")
    finally:
        server.server_close()


def get_visual_qc_files(input_dir):
    return sorted(glob(os.path.join(input_dir, "*_visual_qc.csv")))


def normalize_dataset_name(dataset):
    safe_dataset = str(dataset).strip()
    if not safe_dataset:
        raise ValueError("Dataset name cannot be empty")
    return safe_dataset


def infer_dataset_from_qc_files(csv_files):
    datasets = set()

    for csv_file in csv_files:
        with open(csv_file, "r", encoding="utf-8", newline="") as handle:
            reader = csv.DictReader(handle)
            if not reader.fieldnames or "dataset" not in reader.fieldnames:
                raise ValueError(f"{csv_file} is missing required column: dataset")

            for row in reader:
                dataset = str(row.get("dataset", "")).strip()
                if dataset and dataset != "NA":
                    datasets.add(dataset)

    if len(datasets) == 1:
        return datasets.pop()
    if not datasets:
        raise ValueError("Could not infer dataset from QC CSV files")
    raise ValueError(
        "Found multiple datasets in QC CSV files: "
        + ", ".join(sorted(datasets))
        + ". Use --dataset to choose the output filename."
    )


def combine_visual_qc_csvs(
    csv_files,
    output_path,
    unreviewed_replacement=UNREVIEWED_STATUS,
):
    """Combine build_html.py visual QC CSV files into one CSV."""
    if not csv_files:
        raise ValueError("At least one QC CSV file is required")

    rows = []
    output_columns = None

    for csv_file in csv_files:
        with open(csv_file, "r", encoding="utf-8", newline="") as handle:
            reader = csv.DictReader(handle)
            if not reader.fieldnames:
                raise ValueError(f"{csv_file} has no header row")

            missing_columns = [
                column for column in QC_COLUMNS if column not in reader.fieldnames
            ]
            if missing_columns:
                raise ValueError(
                    f"{csv_file} is missing required columns: {missing_columns}"
                )
            if output_columns is None:
                extra_columns = [
                    column for column in reader.fieldnames if column not in QC_COLUMNS
                ]
                output_columns = QC_COLUMNS + extra_columns

            for row in reader:
                if str(row.get("qc", "")).strip() == UNREVIEWED_STATUS:
                    row["qc"] = unreviewed_replacement
                rows.append(row)

    output_dir = os.path.dirname(output_path)
    if output_dir:
        os.makedirs(output_dir, exist_ok=True)

    with open(output_path, "w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=output_columns,
            extrasaction="ignore",
            lineterminator="\n",
        )
        writer.writeheader()
        writer.writerows(rows)

    return output_path


def combine_qc(
    input_dir,
    output_dir,
    dataset=None,
    pass_unreviewed=False,
):
    """Combine per-figure visual QC CSV sheets and return the output path.

    Args:
        input_dir: Directory containing the *_visual_qc.csv input sheets.
        output_dir: Directory for the combined {dataset}_visual_qc.csv sheet.
        dataset: Output dataset name; inferred from input rows when omitted.
        pass_unreviewed: Replace Unreviewed QC values with PASS when True.
    """
    csv_files = get_visual_qc_files(input_dir)
    if not csv_files:
        raise ValueError(f"No visual QC CSV files found in {input_dir}")

    dataset = (
        normalize_dataset_name(dataset)
        if dataset
        else infer_dataset_from_qc_files(csv_files)
    )
    output_path = os.path.join(output_dir, f"{dataset}_visual_qc.csv")
    output_path_abs = os.path.abspath(output_path)
    csv_files = [
        csv_file
        for csv_file in csv_files
        if os.path.abspath(csv_file) != output_path_abs
    ]
    if not csv_files:
        raise ValueError("No input QC CSV files remain after excluding the output file")

    unreviewed_replacement = "PASS" if pass_unreviewed else UNREVIEWED_STATUS
    return combine_visual_qc_csvs(
        csv_files,
        output_path,
        unreviewed_replacement=unreviewed_replacement,
    )


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Serve visual QC reports or combine visual QC CSV sheets.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    visual_parser = subparsers.add_parser(
        "visual_qc",
        help="Open visual QC HTML reports with automatic CSV load/save.",
        description=(
            "Serve build_html.py visual QC HTML sheets with automatic CSV "
            "load/save through each page's qc-csv-path metadata."
        ),
    )
    visual_parser.add_argument(
        "input_dir",
        help="Directory containing the visual QC HTML files and CSV sheets.",
    )
    visual_parser.add_argument(
        "--start",
        help=(
            "Open the first HTML file whose filename contains this substring "
            "(case-insensitive)."
        ),
    )

    combine_parser = subparsers.add_parser(
        "combine_qc",
        help="Combine per-figure visual QC CSV sheets into one CSV.",
        description="Combine build_html.py visual QC CSV sheets into one CSV.",
    )
    combine_parser.add_argument(
        "--input_dir",
        required=True,
        help="Directory containing per-figure visual QC CSV files.",
    )
    combine_parser.add_argument(
        "--output_dir",
        required=True,
        help="Directory where the combined {dataset}_visual_qc.csv will be written.",
    )
    combine_parser.add_argument(
        "--dataset",
        help=(
            "Dataset name for the output filename. By default, this is inferred "
            "from the dataset column in the input CSV files."
        ),
    )
    combine_parser.add_argument(
        "--pass_unreviewed",
        action="store_true",
        help="Replace Unreviewed entries in the qc column with PASS.",
    )
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    try:
        if args.command == "visual_qc":
            visual_qc(args.input_dir, start=args.start)
        else:
            output_path = combine_qc(
                args.input_dir,
                args.output_dir,
                dataset=args.dataset,
                pass_unreviewed=args.pass_unreviewed,
            )
            print(output_path)
    except (OSError, ValueError) as exc:
        raise SystemExit(f"Error: {exc}") from exc


if __name__ == "__main__":
    main()
