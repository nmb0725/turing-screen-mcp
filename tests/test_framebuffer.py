"""Tests for tile-based dirty rectangle tracking."""

from PIL import Image, ImageDraw

from turing_screen.framebuffer import DirtyRect, DirtyRectTracker


def test_first_frame_is_full():
    tracker = DirtyRectTracker(tile_size=16)
    img = Image.new("RGB", (480, 320), (10, 20, 30))

    rects = tracker.diff(img)
    assert rects == [DirtyRect(0, 0, 480, 320)]


def test_identical_frame_produces_no_rects():
    tracker = DirtyRectTracker(tile_size=16)
    img = Image.new("RGB", (480, 320), (10, 20, 30))

    tracker.diff(img)
    assert tracker.diff(img.copy()) == []


def test_small_region_change_produces_compact_dirty_rect():
    tracker = DirtyRectTracker(tile_size=16)
    base = Image.new("RGB", (480, 320), (0, 0, 0))
    tracker.diff(base)

    updated = base.copy()
    draw = ImageDraw.Draw(updated)
    draw.rectangle((32, 48, 95, 79), fill=(255, 128, 0))

    rects = tracker.diff(updated)
    assert rects == [DirtyRect(32, 48, 64, 32)]
    total_area = sum(r.area for r in rects)
    assert total_area == 64 * 32
    assert total_area < 480 * 320 * 0.02


def test_reset_and_dimension_change_trigger_full_redraw():
    tracker = DirtyRectTracker(tile_size=16)
    img1 = Image.new("RGB", (480, 320), (0, 0, 0))
    tracker.diff(img1)

    tracker.reset()
    assert tracker.diff(img1) == [DirtyRect(0, 0, 480, 320)]

    img2 = Image.new("RGB", (320, 480), (0, 0, 0))
    assert tracker.diff(img2) == [DirtyRect(0, 0, 320, 480)]
