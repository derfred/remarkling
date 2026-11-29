import io

import pytest
from PIL import Image
from rmscene import scene_items as si

from inkbridge.tablet.ink import NO_INK
from inkbridge.errors import BadRequest, NotFound
from inkbridge.reading.reader import parse_pages
from inkbridge.document.renderer import PDF_PT_PER_UNIT
from rmfixtures import line, notebook, page_text, rm_page, rmdoc, sample_pdf
from test_joinpdf import paged_pdf


def unit(x_pt, y_pt, width=510):
    """.rm units of a point (pt) on a PDF page."""
    return ((x_pt - width / 2) / PDF_PT_PER_UNIT, y_pt / PDF_PT_PER_UNIT)


def stroke(*pts, **kw):
    return line([unit(*p) for p in pts], **kw)


async def test_ink_by_region_and_only_what_is_new(bridge, tablet):
    first = stroke((40, 135), (120, 145))  # over "The blast radius ..." at y = 140
    far = stroke((300, 900), (340, 940))
    u = await tablet.upload(rmdoc(sample_pdf(), [rm_page([first])]), "Spec")
    node = await bridge.library.get(u)
    found = await bridge.reader.ink(node)
    [page] = found["pages"]
    [region] = page["regions"]
    assert page["added"] == 1 and page["size"] == [510, 2000] and "blast radius" in region["text"]
    assert region["rect"] == pytest.approx([40, 135, 120, 145], abs=0.2)
    assert found["version"] == node.ink_version and found["since"] is None

    await tablet.ink(u, rm_page([first, far], highlights=[("radius", (*unit(80, 132), 40, 20))]))
    node = await bridge.library.get(u)
    new = await bridge.reader.ink(node, since=found["version"])
    [page] = new["pages"]
    assert page["added"] == 2 and page["removed"] == 0
    assert page["regions"][0]["highlighted"] == ["radius"] and "text" not in page["regions"][1]
    assert (await bridge.reader.ink(node, since=new["version"]))["pages"] == []

    # The same page, erased down to one stroke.
    await tablet.ink(u, rm_page([first]))
    node = await bridge.library.get(u)
    [page] = (await bridge.reader.ink(node, since=new["version"]))["pages"]
    assert (page["added"], page["removed"], page["regions"]) == (0, 2, [])
    with pytest.raises(NotFound, match="ink version"):
        await bridge.reader.ink(node, since="0123")
    with pytest.raises(BadRequest):
        await bridge.reader.ink(node, detail="all")
    assert (await bridge.reader.ink(node, since=NO_INK))["pages"][0]["added"] == 1


async def test_ink_of_several_pages_fetches_only_the_changed_ones(bridge, tablet):
    u = await tablet.upload(rmdoc(paged_pdf(4), [rm_page([stroke((10, 10), (20, 20))])] * 3 + [None]), "Paper")
    node = await bridge.library.get(u)
    version = (await bridge.reader.ink(node))["version"]
    assert [p["page"] for p in (await bridge.reader.ink(node, pages="2-4"))["pages"]] == [2, 3]
    ids = [p for p, _ in node.content.pages]
    await tablet.edit(u, {f"/{ids[3]}.rm": rm_page([stroke((10, 10), (20, 20))])})
    node = await bridge.library.get(u)
    before = bridge.transport.blob_fetches
    found = await bridge.reader.ink(node, since=version)
    assert [(p["page"], p["added"]) for p in found["pages"]] == [(4, 1)]
    assert bridge.transport.blob_fetches - before <= 2  # its strokes; the PDF was at hand


async def test_unreadable_base_is_said(bridge, tablet, cloud_fake):
    """The earlier strokes are neither stored nor in the cloud any more."""
    old = rm_page([stroke((10, 10), (20, 20))])
    u = await tablet.upload(rmdoc(sample_pdf(), [old]), "Spec")
    node = await bridge.library.get(u)
    version = bridge.reader.info(node, await bridge.library.nodes())["ink"]["version"]
    [h] = node.ink.values()
    await tablet.ink(u, rm_page([stroke((10, 10), (20, 20)), stroke((50, 50), (60, 60))]))
    del cloud_fake.blobs[h]
    [page] = (await bridge.reader.ink(await bridge.library.get(u), since=version))["pages"]
    assert page["added"] == 2 and "no longer be read" in page["note"]


async def test_broken_strokes_do_not_hide_the_other_pages(bridge, tablet):
    u = await tablet.upload(rmdoc(paged_pdf(2), [b"broken", rm_page([stroke((1, 1), (2, 2))])]), "Paper")
    pages = (await bridge.reader.ink(await bridge.library.get(u)))["pages"]
    assert "unreadable" in pages[0]["error"] and pages[1]["added"] == 1


async def test_strokes_detail_and_answer_areas(bridge, tablet):
    u = await tablet.upload(rmdoc(sample_pdf(), [rm_page([stroke((60, 210), (80, 220)), stroke((60, 500), (80, 510))])]), "Form")
    bridge.store.info_set(u, areas=[{"name": "F1", "page": 0, "rect": [50, 200, 300, 260]},
                                    {"name": "F2", "page": 0, "rect": [50, 300, 300, 360]}])
    node = await bridge.library.get(u)
    [page] = (await bridge.reader.ink(node))["pages"]
    assert page["areas"] == {"F1": 1}
    assert page["regions"][0]["areas"] == ["F1"] and "areas" not in page["regions"][1]
    [page] = (await bridge.reader.ink(node, detail="strokes"))["pages"]
    s, m = page["strokes"][0], page["mapping"]
    x, y = s["points"][0][:2]
    assert (x * m["scale"] + m["x0"], y * m["scale"] + m["y0"]) == pytest.approx((60, 210), abs=0.1)
    assert len(s["points"][0]) == len(page["fields"]) and s["id"]


async def test_text_by_page(bridge, tablet):
    typed = page_text([(si.ParagraphStyle.PLAIN, "my typed note")])
    doc = rmdoc(paged_pdf(3), [rm_page([stroke((1, 1), (2, 2))]), rm_page([], text=typed), None])
    u = await tablet.upload(doc, "Paper")
    node = await bridge.library.get(u)
    for _ in range(2):  # from the PDF, then from the index
        pages = (await bridge.reader.text(node))["pages"]
        assert [p["page"] for p in pages] == [1, 2, 3] and all(p["print"] for p in pages)
        assert pages[0]["handwriting"] == "not transcribed" and pages[1]["typed"] == "my typed note"
        await bridge.text_index.step()
    assert [p["page"] for p in (await bridge.reader.text(node, "2"))["pages"]] == [2]
    for bad, error in (("9", NotFound), ("x", BadRequest), ("3-1", BadRequest)):
        with pytest.raises(error):
            await bridge.reader.text(node, bad)


async def test_long_text_is_paged(bridge, tablet, monkeypatch):
    from inkbridge.reading import reader as reading

    u = await tablet.upload(rmdoc(paged_pdf(5), [None] * 5), "Paper")
    node = await bridge.library.get(u)
    monkeypatch.setattr(reading, "TEXT_CHARS", 10)
    spec, got = None, []
    while True:
        out = await bridge.reader.text(node, spec)
        got += [p["page"] for p in out["pages"]]
        if "next" not in out:
            break
        spec = out["next"]
    assert got == [1, 2, 3, 4, 5]


async def test_notebook_text_skips_empty_pages(bridge, tablet):
    u = await tablet.upload(notebook([None, rm_page([line([(0, 1), (2, 3)])]), None]), "Notes")
    assert (await bridge.reader.text(await bridge.library.get(u)))["pages"] == [
        {"page": 2, "handwriting": "not transcribed"}]


async def test_page_images(bridge, tablet):
    old = line([unit(100, 100), unit(400, 100)], width=40)
    u = await tablet.upload(rmdoc(sample_pdf(), [rm_page([old])]), "Spec")
    node = await bridge.library.get(u)
    version = (await bridge.reader.ink(node))["version"]
    await tablet.ink(u, rm_page([old, line([unit(100, 300), unit(400, 300)], width=40)]))
    node = await bridge.library.get(u)

    def image(data):
        return Image.open(io.BytesIO(data)).convert("L")

    band = image(await bridge.reader.png(node, 1, top=50, bottom=350))
    assert band.size == (1020, 600)
    both = image(await bridge.reader.png(node, 1))
    assert both.getpixel((500, 200)) < 60 and both.getpixel((500, 600)) < 60
    faded = image(await bridge.reader.png(node, 1, since=version))
    assert 120 < faded.getpixel((500, 200)) < 240 and faded.getpixel((500, 600)) < 60
    assert image(await bridge.reader.png(node, 1, ink=False)).getpixel((500, 200)) == 255
    by_id = await bridge.reader.png(node, node.content.pages[0][0], width=200)
    assert image(by_id).width == 200
    for missing in (2, 0, "nope"):
        with pytest.raises(NotFound):
            await bridge.reader.png(node, missing)


async def test_large_notebooks_fetch_only_the_page(bridge, tablet):
    u = await tablet.upload(notebook([rm_page([line([(i, 1), (2, 3)])]) for i in range(40)]), "Big")
    node = await bridge.library.get(u)
    before = bridge.transport.blob_fetches
    assert await bridge.reader.png(node, 33, width=100)
    assert bridge.transport.blob_fetches - before <= 3


def test_parse_pages():
    assert parse_pages(None) is None and parse_pages("3,1-2, 2") == [1, 2, 3]
    for bad in ("0", "a", "2-", "5-1", "1-99999"):
        with pytest.raises(BadRequest):
            parse_pages(bad)
