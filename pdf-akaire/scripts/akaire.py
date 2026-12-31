# /// script
# requires-python = ">=3.10"
# dependencies = ["pymupdf>=1.24"]
# ///
"""PDF の校正コメントを番号付きで管理し、青字(提案)・赤字(採用/指示)として書き込む。
字句の誤りには、コメントと同じ色の波線を引く。

状態は JSON ファイルが唯一の正本で、PDF は毎回、原本から作り直す。
adopt / reject などは状態だけを変え、PDF に反映するのは render だけである。
"""
from __future__ import annotations

import argparse
import hashlib
import html
import json
import re
import sys
import unicodedata
from pathlib import Path

import pymupdf

BLUE = (0.0, 0.2, 0.8)
RED = (0.82, 0.0, 0.0)
MARK = (0.75, 0.86, 1.0)      # 該当箇所のハイライト色
DEFAULT_FONT_SIZE = 8.0
EDGE = 14.0                   # 用紙の端とコメントの間隔(pt)
GAP = 3.0                     # コメント同士の間隔(pt)
BODY_GAP = 6.0                # コメントと本文の間隔(pt)
MIN_WIDTH = 300.0             # コメント欄の最小幅(pt)
MEASURE_HEIGHT = 2000.0       # 高さを測るための仮の枠(pt)
SHEET_COLUMNS = 3
SHEET_ROWS = 2

PROPOSED, ADOPTED, REJECTED = "proposed", "adopted", "rejected"
STATUS_LABEL = {PROPOSED: "未決", ADOPTED: "採用", REJECTED: "不採用"}


def fail(message: str) -> None:
    sys.exit(f"エラー: {message}")


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load(path: Path) -> dict:
    if not path.exists():
        fail(f"状態ファイルがありません: {path}")
    return json.loads(path.read_text(encoding="utf-8"))


def save(path: Path, state: dict) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


# ---------------------------------------------------------------- 状態の操作

def parse_ids(tokens: list[str], state: dict) -> list[str]:
    """「1 3,5 8-10 R2」のような指定を、実在する ID の一覧にする。"""
    known = {item["id"] for item in state["items"]}
    ids: list[str] = []
    text = unicodedata.normalize("NFKC", " ".join(tokens)).replace("、", ",")
    text = re.sub(r"\s*[-~〜–]\s*", "-", text)
    for token in re.split(r"[,\s]+", text):
        if not token:
            continue
        token = token.upper()
        span = re.fullmatch(r"(R?)(\d+)-R?(\d+)", token)
        if span:
            first, last = int(span[2]), int(span[3])
            if first > last:
                fail(f"範囲の指定が逆です: {token}")
            ids += [f"{span[1]}{n}" for n in range(first, last + 1)]
        else:
            ids.append(token)
    missing = [i for i in ids if i not in known]
    if missing:
        fail(f"番号がありません: {', '.join(missing)}（何も変更していません）")
    return list(dict.fromkeys(ids))


def find(state: dict, item_id: str) -> dict:
    return next(item for item in state["items"] if item["id"] == item_id)


def is_box(value: object) -> bool:
    """画像の中の文字に波線を引くための矩形 [x0, y0, x1, y1] かどうか。"""
    return (isinstance(value, list) and len(value) == 4
            and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in value)
            and value[0] < value[2] and value[1] < value[3])


def parse_wavy(values: list[str]) -> list:
    """コマンドラインの --wavy を読む。「[」で始まり矩形として読めるものは位置、ほかは語句とする。"""
    parsed = []
    for value in values:
        try:
            box = json.loads(value) if value.startswith("[") else None
        except json.JSONDecodeError:
            box = None
        parsed.append(box if is_box(box) else value)
    return parsed


def validate(entry: dict, page_count: int) -> dict:
    page, text = entry.get("page"), str(entry.get("text", "")).strip()
    if not isinstance(page, int) or not 1 <= page <= page_count:
        fail(f"page は 1〜{page_count} の PDF ページ番号にしてください: {entry}")
    if not text:
        fail(f"text が空です: {entry}")
    anchors = entry.get("anchors", [])
    if not isinstance(anchors, list) or not all(isinstance(a, str) for a in anchors):
        fail(f"anchors は文字列の配列にしてください: {entry}")
    wavy = entry.get("wavy", [])
    if not isinstance(wavy, list) or not all(isinstance(w, str) and w.strip() or is_box(w) for w in wavy):
        fail(f"wavy は語句か [x0, y0, x1, y1] の配列にしてください: {entry}")
    return {"page": page, "text": text, "anchors": anchors, "wavy": wavy}


def snapshot(state: dict) -> dict:
    """PDF の見た目に関わる部分だけを取り出す(未反映の判定に使う)。"""
    return {i["id"]: [i["page"], i["text"], i["anchors"], i["status"], i.get("wavy", [])] for i in state["items"]}


def pending(state: dict) -> list[str]:
    before, now = state.get("rendered") or {}, snapshot(state)
    return [i for i in now if before.get(i) != now[i]]


def printed(state: dict, page: int) -> str:
    offset = state["page_offset"]
    if not offset:
        return f"p.{page}"
    return f"本文p.{page - offset}" if page > offset else f"PDF{page}ページ"


def cmd_init(args: argparse.Namespace) -> None:
    source = Path(args.pdf).expanduser().resolve()
    state_path = Path(args.state)
    if state_path.exists():
        fail(f"状態ファイルがすでにあります。続きから作業してください: {state_path}")
    with pymupdf.open(source) as doc:
        if not doc.is_pdf or doc.needs_pass:
            fail("PDF ではないか、パスワードで保護されています")
        count = len(doc)
        empty = [p.number + 1 for p in doc if not p.get_text().strip()]
    output = Path(args.output).expanduser().resolve() if args.output else \
        state_path.resolve().parent / f"{source.stem}_赤入れ.pdf"
    if output == source:
        fail("出力先が原本と同じです")
    if output.exists():
        fail(f"出力先に別のファイルがあります。--output で変えてください: {output}")
    state_path.parent.mkdir(parents=True, exist_ok=True)
    save(state_path, {
        "source": str(source), "source_sha256": digest(source), "output": str(output),
        "output_sha256": None, "page_count": count, "page_offset": args.page_offset,
        "font_size": args.font_size, "next_number": 1, "next_red": 1, "items": [], "rendered": None,
    })
    print(f"{count}ページ。出力先: {output}")
    if empty:
        print(f"文字を取り出せないページ（画像か空白）: {empty}")


def cmd_propose(args: argparse.Namespace) -> None:
    state = load(args.state)
    entries = json.loads(Path(args.json).read_text(encoding="utf-8"))
    checked = [validate(e, state["page_count"]) for e in entries]
    first = state["next_number"]
    for entry in checked:
        state["items"].append({"id": str(state["next_number"]), "status": PROPOSED, **entry})
        state["next_number"] += 1
    save(args.state, state)
    print(f"提案 {first}〜{state['next_number'] - 1} を追加しました（未反映）")


def cmd_instruct(args: argparse.Namespace) -> None:
    state = load(args.state)
    entry = validate({"page": args.page, "text": args.text, "anchors": args.anchor,
                      "wavy": parse_wavy(args.wavy)}, state["page_count"])
    item_id = f"R{state['next_red']}"
    state["next_red"] += 1
    state["items"].append({"id": item_id, "status": ADOPTED, **entry})
    save(args.state, state)
    print(f"{item_id} を赤字で追加しました（未反映）")


def cmd_decide(args: argparse.Namespace) -> None:
    state = load(args.state)
    ids = parse_ids(args.ids, state)
    status = {"adopt": ADOPTED, "reject": REJECTED, "reopen": PROPOSED}[args.command]
    for item_id in ids:
        find(state, item_id)["status"] = status
    save(args.state, state)
    print(f"{STATUS_LABEL[status]}: {', '.join(ids)}（未反映）")


def cmd_edit(args: argparse.Namespace) -> None:
    state = load(args.state)
    item = find(state, parse_ids([args.id], state)[0])
    entry = {"page": args.page or item["page"], "text": args.text or item["text"],
             "anchors": item["anchors"] if args.anchor is None else args.anchor,
             "wavy": item.get("wavy", []) if args.wavy is None else parse_wavy(args.wavy)}
    item.update(validate(entry, state["page_count"]))
    save(args.state, state)
    print(f"{item['id']} を変更しました（未反映）")


def cmd_list(args: argparse.Namespace) -> None:
    state = load(args.state)
    changed = set(pending(state))
    for item in state["items"]:
        if args.status and item["status"] != args.status:
            continue
        flag = " *未反映" if item["id"] in changed else ""
        print(f"[{item['id']}] {STATUS_LABEL[item['status']]} {printed(state, item['page'])}{flag}: {item['text']}")
    counts = {s: sum(i["status"] == s for i in state["items"]) for s in STATUS_LABEL}
    print(" / ".join(f"{STATUS_LABEL[s]} {n}" for s, n in counts.items()) + f" / 未反映 {len(changed)}")


# ---------------------------------------------------------------- PDF への書き込み

def squash(text: str) -> str:
    return "".join(unicodedata.normalize("NFKC", text).split())


def locate(page: pymupdf.Page, phrase: str) -> list[pymupdf.Rect]:
    """空白や改行の違いを無視して語句を探し、行ごとの矩形を返す。"""
    stream, owners, boxes = [], [], []
    for block in page.get_text("rawdict")["blocks"]:
        for line_number, line in enumerate(block.get("lines", [])):
            for span in line["spans"]:
                for char in span["chars"]:
                    boxes.append(((block["number"], line_number), pymupdf.Rect(char["bbox"])))
                    for c in squash(char["c"]):
                        stream.append(c)
                        owners.append(len(boxes) - 1)
    haystack, needle = "".join(stream), squash(phrase)
    start = haystack.find(needle) if needle else -1
    if start < 0:
        return []
    lines: dict[tuple, pymupdf.Rect] = {}
    for index in dict.fromkeys(owners[start:start + len(needle)]):
        key, box = boxes[index]
        lines[key] = lines[key] | box if key in lines else pymupdf.Rect(box)
    return list(lines.values())


def markup(text: str) -> str:
    # 欧文の直後の全角中点は代替フォントで欠けるため、描画だけ半角中点にする
    text = re.sub(r"(?<=[\x21-\x7e])・", "･", text)
    return f'<div>{html.escape(text, quote=False)}</div>'.replace("\n", "<br/>")


def style(color: tuple, size: float) -> str:
    rgb = "#" + "".join(f"{round(c * 255):02x}" for c in color)
    return f"* {{margin:0; padding:0; font-family:sans-serif; font-size:{size}pt; line-height:1.25; color:{rgb};}}"


def measure(text: str, width: float, color: tuple, size: float) -> float:
    with pymupdf.open() as scratch:
        page = scratch.new_page(width=width, height=MEASURE_HEIGHT)
        spare, scale = page.insert_htmlbox(page.rect, markup(text), css=style(color, size))
    if spare < 0 or scale < 1:
        fail(f"コメントが長すぎます: {text[:30]}…")
    return MEASURE_HEIGHT - spare + 1


def add_comment(doc: pymupdf.Document, page: pymupdf.Page, rect: pymupdf.Rect, item: dict,
                text: str, color: tuple, size: float) -> None:
    """編集・削除できる FreeText 注釈を置き、見た目は自前で組んだものに差し替える。"""
    number = page.number              # 仮ページの増減で page が無効になるため控える
    with pymupdf.open() as card:
        sheet = card.new_page(width=rect.width, height=rect.height)
        sheet.insert_htmlbox(sheet.rect, markup(text), css=style(color, size), scale_low=0.9)
        card.subset_fonts()           # 日本語フォントを丸ごと埋め込むと1件で約1.7MB増える
        carrier = doc.new_page(-1, width=rect.width, height=rect.height)
        form = carrier.show_pdf_page(carrier.rect, card, 0)
    doc.delete_page(-1)
    page = doc[number]
    annot = page.add_freetext_annot(rect, "x", fontsize=size, text_color=color)
    label = f"提案 {item['id']}" if item["status"] == PROPOSED else f"赤入れ {item['id']}"
    annot.set_info(title=label, content=text)
    doc.xref_set_key(annot.xref, "AP", f"<</N {form} 0 R>>")


def content_box(page: pymupdf.Page) -> pymupdf.Rect:
    """文字・画像・図形がある範囲。用紙全体を覆う背景は除く。"""
    limit = page.rect.get_area() * 0.95
    boxes = [pymupdf.Rect(b[:4]) for b in page.get_text("blocks")]
    boxes += [pymupdf.Rect(i["bbox"]) for i in page.get_image_info()]
    boxes += [pymupdf.Rect(d["rect"]) for d in page.get_drawings()]
    boxes = [b & page.rect for b in boxes if b.intersects(page.rect)]
    boxes = [b for b in boxes if b.get_area() < limit]
    if not boxes:
        return pymupdf.Rect(page.rect.width * .12, page.rect.height * .5, page.rect.width * .88, page.rect.height)
    return pymupdf.Rect(min(b.x0 for b in boxes), min(b.y0 for b in boxes),
                        max(b.x1 for b in boxes), max(b.y1 for b in boxes))


def draw_wavy(page: pymupdf.Page, item: dict, shift: float) -> list[str]:
    """字句の誤りに波線を引く。語句は本文から探し、矩形は元のページでの位置として扱う。"""
    warnings = []
    for target in item.get("wavy", []):
        if isinstance(target, str):
            lines = locate(page, target)
        else:
            box = pymupdf.Rect(target) + (0, shift, 0, shift)
            lines = [box] if page.rect.contains(box) else []
        if not lines:
            warnings.append(f"[{item['id']}] PDF{page.number + 1}ページに波線の対象がありません: {target}")
            continue
        wave = page.add_squiggly_annot(lines)
        wave.set_colors(stroke=BLUE if item["status"] == PROPOSED else RED)
        wave.set_info(title=f"提案 {item['id']}" if item["status"] == PROPOSED else f"赤入れ {item['id']}")
        wave.update()
    return warnings


def draw_page(doc: pymupdf.Document, number: int, items: list[dict], size: float) -> list[str]:
    warnings = []
    page = doc[number - 1]
    if page.rotation:
        page.remove_rotation()
    body = content_box(page)
    x0, x1 = max(body.x0, EDGE), min(body.x1, page.rect.width - EDGE)
    if x1 - x0 < min(MIN_WIDTH, page.rect.width - 2 * EDGE):
        x0, x1 = page.rect.width * .12, page.rect.width * .88
    cards = []
    for item in items:
        color = BLUE if item["status"] == PROPOSED else RED
        text = f"【{item['id']}】{item['text']}" if item["status"] == PROPOSED else item["text"]
        cards.append((item, text, color, measure(text, x1 - x0, color, size)))
    needed = EDGE + sum(c[3] + GAP for c in cards) + BODY_GAP
    shift = 0.0                          # 用紙を延ばしたときに本文が下がる量
    if needed > body.y0:                 # 上余白に収まらなければ、用紙を上に延ばす
        box = page.mediabox
        page.set_mediabox(pymupdf.Rect(box.x0, box.y0, box.x1, box.y1 + needed - body.y0))
        page = doc[number - 1]
        shift = needed - body.y0
        warnings.append(f"PDF{number}ページ: 上余白が足りず、用紙を{shift:.0f}pt延ばしました")
    for item in items:
        for anchor in item["anchors"]:
            hits = locate(page, anchor)
            if not hits:
                warnings.append(f"[{item['id']}] PDF{number}ページに語句がありません: {anchor}")
                continue
            mark = page.add_highlight_annot(hits)
            mark.set_colors(stroke=MARK)
            mark.set_info(title=f"提案 {item['id']}" if item["status"] == PROPOSED else f"赤入れ {item['id']}")
            mark.update()
        warnings += draw_wavy(page, item, shift)
    y = EDGE
    for item, text, color, height in cards:
        add_comment(doc, page, pymupdf.Rect(x0, y, x1, y + height), item, text, color, size)
        page = doc[number - 1]
        y += height + GAP
    return warnings


def previews(output: Path, folder: Path, pages: list[int]) -> list[Path]:
    folder.mkdir(parents=True, exist_ok=True)
    for old in folder.glob("preview_*.png"):
        old.unlink()
    made, per_sheet = [], SHEET_COLUMNS * SHEET_ROWS
    with pymupdf.open(output) as doc:
        for start in range(0, len(pages), per_sheet):
            with pymupdf.open() as sheet:
                canvas = sheet.new_page(width=600 * SHEET_COLUMNS, height=850 * SHEET_ROWS)
                for slot, number in enumerate(pages[start:start + per_sheet]):
                    x, y = 600 * (slot % SHEET_COLUMNS), 850 * (slot // SHEET_COLUMNS)
                    canvas.insert_image(pymupdf.Rect(x + 4, y + 4, x + 596, y + 846),
                                        pixmap=doc[number - 1].get_pixmap(dpi=110))
                path = folder / f"preview_{start // per_sheet + 1}.png"
                canvas.get_pixmap(dpi=80).save(path)
                made.append(path)
    return made


def cmd_render(args: argparse.Namespace) -> None:
    state = load(args.state)
    source, output = Path(state["source"]), Path(state["output"])
    if not source.exists() or digest(source) != state["source_sha256"]:
        fail("原本が見つからないか、内容が変わっています")
    if output.exists() and digest(output) != state["output_sha256"] and not args.force:
        fail(f"出力ファイルが別の方法で編集されています。上書きすると失われます: {output}")
    before = state.get("rendered") or {}
    changed = {i for i in pending(state)}
    pages = {i["page"] for i in state["items"] if i["id"] in changed} | \
            {before[i][0] for i in changed if i in before}
    warnings: list[str] = []
    with pymupdf.open(source) as doc:
        order = {ADOPTED: 0, PROPOSED: 1}
        visible = [i for i in state["items"] if i["status"] != REJECTED]
        for number in sorted({i["page"] for i in visible}):
            here = sorted((i for i in visible if i["page"] == number), key=lambda i: order[i["status"]])
            warnings += draw_page(doc, number, here, state["font_size"])
        temporary = output.with_suffix(".tmp.pdf")
        doc.save(temporary, garbage=4, deflate=True, use_objstms=1)  # 重複した部品もまとめて小さくする
    temporary.replace(output)
    state["output_sha256"], state["rendered"] = digest(output), snapshot(state)
    save(args.state, state)
    print(f"反映しました: {output}")
    for path in previews(output, args.state.resolve().parent / "preview", sorted(pages)):
        print(f"確認用の画像: {path}")
    for warning in warnings:
        print(f"注意: {warning}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, required=True, help="状態ファイル(JSON)")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("init", help="原本を登録する")
    p.add_argument("pdf")
    p.add_argument("--output")
    p.add_argument("--page-offset", type=int, default=0, help="PDFページ − 印刷されたページ番号")
    p.add_argument("--font-size", type=float, default=DEFAULT_FONT_SIZE)
    p.set_defaults(run=cmd_init)
    p = sub.add_parser("propose", help="青字の提案を JSON から追加する")
    p.add_argument("json")
    p.set_defaults(run=cmd_propose)
    p = sub.add_parser("instruct", help="ユーザーが指示した赤字を追加する")
    p.add_argument("--page", type=int, required=True)
    p.add_argument("--text", required=True)
    p.add_argument("--anchor", action="append", default=[])
    p.add_argument("--wavy", action="append", default=[], help="波線を引く語句、または '[x0, y0, x1, y1]'")
    p.set_defaults(run=cmd_instruct)
    for name, note in (("adopt", "採用"), ("reject", "不採用"), ("reopen", "未決に戻す")):
        p = sub.add_parser(name, help=note)
        p.add_argument("ids", nargs="+", help="例: 1 3,5 8-10 R2")
        p.set_defaults(run=cmd_decide)
    p = sub.add_parser("edit", help="文言・ページ・ハイライトを変える")
    p.add_argument("id")
    p.add_argument("--text")
    p.add_argument("--page", type=int)
    p.add_argument("--anchor", action="append")
    p.add_argument("--wavy", action="append", help="波線を引く語句、または '[x0, y0, x1, y1]'")
    p.set_defaults(run=cmd_edit)
    p = sub.add_parser("list", help="一覧")
    p.add_argument("--status", choices=list(STATUS_LABEL))
    p.set_defaults(run=cmd_list)
    p = sub.add_parser("render", help="PDF に反映する")
    p.add_argument("--force", action="store_true", help="外部で編集された出力を上書きする")
    p.set_defaults(run=cmd_render)
    args = parser.parse_args()
    args.run(args)


if __name__ == "__main__":
    main()
