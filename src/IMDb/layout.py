# -*- coding: UTF-8 -*-
# Shared look for the plugin's full-screen layout.
# Every skin here is drawn for 1920x1080 and scaled to the desktop at run time,
# so the same screens work on HD (1280), FHD (1920), WQHD (2560) and UHD (3840).
from os.path import isfile
from re import sub

from Tools.Directories import SCOPE_PLUGINS, resolveFilename

BASE_WIDTH = 1920.0

# Colours (enigma2 #AARRGGBB, 00 = opaque).
C_BG = "#00141414"
C_BAR = "#001c1c1c"
C_KEY = "#00262626"
C_TEXT = "#00ffffff"
C_DIM = "#00a0a0a0"
C_ACCENT = "#00f5c518"  # IMDb yellow
C_LINK = "#0033b5e5"
C_SEL = "#00333333"


def factor():
	try:
		from enigma import getDesktop
		return getDesktop(0).size().width() / BASE_WIDTH
	except Exception:
		return 1.0


def s(value):
	# Scale one 1920-based length to the desktop.
	return round(value * factor())


def scaler():
	# s() with the factor read once: for code that scales many values in a row (list entries).
	f = factor()
	return lambda value: round(value * f)


def scaleSkin(skin):
	f = factor()
	if abs(f - 1.0) < 0.01:
		return skin

	def scaleValues(match):
		values = []
		for value in match.group(2).split(","):
			value = value.strip()
			values.append(str(round(int(value) * f)) if value.lstrip("-").isdigit() else value)
		return '%s="%s"' % (match.group(1), ",".join(values))
	skin = sub(r'\b(position|size|itemHeight|scrollbarWidth|borderWidth|scrollbarSliderBorderWidth|ringWidth)="([^"]+)"', scaleValues, skin)
	return sub(r'font="(\w+);(\d+)"', lambda m: 'font="%s;%d"' % (m.group(1), max(10, round(int(m.group(2)) * f))), skin)


def screenSkin(name, body, keys=("red", "green", "yellow", "blue"), menu=True, subtitle=True):
	# Full-screen frame: header with logo, screen title and clock; footer with colour keys and status.
	colours = {"red": "#00e01010", "green": "#0010a010", "yellow": "#00d0a000", "blue": "#002040d0"}
	footer = []
	x = 80
	for key in keys:
		footer.append('<eLabel position="%d,970" size="6,50" backgroundColor="%s" zPosition="1" />' % (x, colours[key]))
		footer.append('<widget name="key_%s" position="%d,970" size="194,50" font="Regular;30" halign="center" valign="center" backgroundColor="%s" foregroundColor="%s" zPosition="1" />' % (key, x + 6, C_KEY, C_TEXT))
		x += 230
	if menu:
		footer.append('<eLabel position="%d,970" size="120,50" text="MENU" font="Regular;26" halign="center" valign="center" backgroundColor="%s" foregroundColor="%s" zPosition="1" />' % (x, C_KEY, C_TEXT))
		x += 150
	footer.append('<widget name="statusbar" position="%d,970" size="%d,50" font="Regular;28" halign="right" valign="center" backgroundColor="%s" foregroundColor="%s" transparent="1" zPosition="1" />' % (x, 1840 - x, C_BAR, C_DIM))
	header = [
		'<eLabel position="0,0" size="1920,120" backgroundColor="%s" zPosition="-1" />' % C_BAR,
		'<eLabel position="60,42" size="6,46" backgroundColor="%s" zPosition="1" />' % C_ACCENT,
		'<eLabel position="85,30" size="200,70" text="IMDb" font="Regular;48" valign="center" backgroundColor="%s" foregroundColor="%s" transparent="1" zPosition="1" />' % (C_BAR, C_TEXT),
		'<widget source="global.CurrentTime" render="Label" position="1560,30" size="300,70" font="Regular;44" halign="right" valign="center" backgroundColor="%s" foregroundColor="%s" transparent="1" zPosition="1"><convert type="ClockToText">Default</convert></widget>' % (C_BAR, C_TEXT),
		'<eLabel position="0,930" size="1920,150" backgroundColor="%s" zPosition="-1" />' % C_BAR,
	]
	if subtitle:
		header.append('<widget source="Title" render="Label" position="280,30" size="1260,70" font="Regular;32" valign="center" backgroundColor="%s" foregroundColor="%s" transparent="1" zPosition="1" />' % (C_BAR, C_DIM))
	skin = '<screen name="%s" position="0,0" size="1920,1080" flags="wfNoBorder" backgroundColor="%s">\n\t%s\n\t%s\n\t%s\n</screen>' % (
		name, C_BG, "\n\t".join(header), body.strip(), "\n\t".join(footer))
	return scaleSkin(skin)


def pluginFile(name):
	return resolveFilename(SCOPE_PLUGINS, "Extensions/IMDb/" + name)


def ringColour(rating):
	# Red below 5, IMDb yellow up to 7, green from 7.
	return (230, 64, 51) if rating < 5 else (245, 197, 24) if rating < 7 else (77, 199, 89)


def writePng(path, width, height, rows):
	# Minimal RGBA PNG writer (zlib only), so no image library is needed.
	from struct import pack
	from zlib import compress, crc32

	def chunk(kind, data):
		return pack(">I", len(data)) + kind + data + pack(">I", crc32(kind + data) & 0xffffffff)
	raw = b"".join(b"\x00" + bytes(row) for row in rows)
	with open(path, "wb") as f:
		f.write(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)) + chunk(b"IDAT", compress(raw, 6)) + chunk(b"IEND", b""))


def nativeRing():
	# openATV's eSlider can draw a ring itself (orientation="orCircular"); older images can't.
	from enigma import eSlider
	return hasattr(eSlider, "orCircular")


def ringImage(rating, size):
	# Fallback for images without a circular eSlider: draw the rating ring (anti-aliased arc with
	# round ends over a faint track) into a PNG and return its path; cached in /tmp per size and
	# 0.1 rating step (IMDb ratings have one decimal, so the colour matches ringColour(rating)).
	from math import atan2, cos, pi, sin, sqrt
	from os import remove, replace
	from threading import get_ident
	pct = round(max(0.0, min(10.0, float(rating or 0))) * 10)
	path = "/tmp/imdb-ring-%d-%03d.png" % (size, pct)
	if isfile(path):
		return path
	r, g, b = ringColour(pct / 10.0)
	half = size / 2.0
	lw = max(3.0, size * 0.075)
	mid = half - lw / 2.0 - 1
	sweep = 2 * pi * pct / 100.0
	caps = [(half + mid * sin(a), half - mid * cos(a)) for a in (0.0, sweep)] if 0 < pct < 100 else []
	trackAlpha = 46 / 255.0
	rows = []
	for y in range(size):
		row = []
		py = y + 0.5
		for x in range(size):
			px = x + 0.5
			dx, dy = px - half, py - half
			ring = min(1.0, lw / 2.0 - abs(sqrt(dx * dx + dy * dy) - mid) + 0.5)  # 1-pixel soft edge
			if ring <= 0:  # Outside the band; the round ends lie inside it.
				row += (0, 0, 0, 0)
				continue
			arc = 0.0
			if pct:
				if pct == 100 or atan2(dx, -dy) % (2 * pi) <= sweep:  # 0 at the top, clockwise
					arc = ring
				for cx, cy in caps:  # round ends, past the cut of the arc
					arc = max(arc, min(1.0, lw / 2.0 - sqrt((px - cx) ** 2 + (py - cy) ** 2) + 0.5))
			# The arc (colour, alpha arc) over the faint white track (alpha trackAlpha * ring).
			track = trackAlpha * ring * (1 - arc)
			alpha = arc + track
			row += (round((r * arc + 255 * track) / alpha), round((g * arc + 255 * track) / alpha), round((b * arc + 255 * track) / alpha), round(255 * alpha))
		rows.append(row)
	temp = "%s.%d.tmp" % (path, get_ident())  # Never leave a half-written file under the cached name.
	try:
		writePng(temp, size, size, rows)
		replace(temp, path)
	except Exception:
		if isfile(temp):
			remove(temp)
		raise
	return path


def yearRange(year, endYear):
	# "2008" or "2008-2013" (a series that ended in its first year shows one year).
	return "%s-%s" % (year, endYear) if endYear and endYear != year else str(year)


def stars(rating):
	return "\u2605 %.1f" % rating


def formatVotes(n):
	try:
		n = int(n)
	except Exception:
		return ""
	if n >= 999950:  # From here "%.1fK" would round up to "1000.0K".
		return "%.1fM" % (n / 1000000.0)
	if n >= 1000:
		return "%.1fK" % (n / 1000.0)
	return str(n)


def imdbImageUrl(url, width=None, height=None, crop=None, top=False):
	# Ask Amazon's image service for the size we need (much smaller downloads than the original).
	# crop=(srcWidth, srcHeight) fills width x height exactly, cutting the overflow in the middle
	# (top=True: a taller image keeps its top, so faces stay in the picture).
	if not url:
		return url
	if "._V1_" in url:
		base = url.split("._V1_")[0]
	else:
		head, slash, name = url.rpartition("/")  # Drop an extension of the file name only, never a dot of the host.
		base = head + slash + name.rsplit(".", 1)[0]
	if crop and width and height and crop[0] and crop[1]:
		srcW, srcH = float(crop[0]), float(crop[1])
		if srcW / srcH > float(width) / height:  # Wider than the box: fit the height, crop the sides.
			scaledW = round(srcW * height / srcH)
			return "%s._V1_QL75_UY%d_CR%d,0,%d,%d_.jpg" % (base, height, max(0, (scaledW - width) // 2), width, height)
		scaledH = round(srcH * width / srcW)
		return "%s._V1_QL75_UX%d_CR0,%d,%d,%d_.jpg" % (base, width, 0 if top else max(0, (scaledH - height) // 2), width, height)
	if width:
		return "%s._V1_QL75_UX%d_.jpg" % (base, width)
	if height:
		return "%s._V1_QL75_UY%d_.jpg" % (base, height)
	return url


def fitUrl(url, srcWidth, srcHeight, boxWidth, boxHeight):
	# Largest size that fits the box keeping the aspect ratio.
	if srcWidth and srcHeight and float(srcWidth) / srcHeight > float(boxWidth) / boxHeight:
		return imdbImageUrl(url, width=boxWidth)
	return imdbImageUrl(url, height=boxHeight)


_decodeRetries = {}  # id(ePicLoad) -> eTimer of a pending retry (kept alive here).


def oneMissingPixel(filename, width, height):
	# ePicLoad fills the border around a fitted picture only from a border of two pixels on: when
	# the picture ends up one pixel narrower or lower than the widget, that column or row shows
	# garbage. Such a picture is stretched by the pixel instead. Needs Pillow (reads the header only).
	try:
		from PIL import Image
		with Image.open(filename) as image:
			srcW, srcH = image.size
	except Exception:
		return False
	if srcW <= 0 or srcH <= 0:
		return False
	if srcH * width <= height * srcW:  # The same sums as ePicLoad's resizePic().
		fitW, fitH = width, srcH * width // srcW
	else:
		fitW, fitH = srcW * height // srcH, height
	return 1 in (width - fitW, height - fitH)


def decodeInto(load, widget, filename, tries=20):
	# Decode a picture for a Pixmap widget, fitted to its size (aspect kept); the ePicLoad's
	# PictureData callback sets the result.
	if not widget.instance:
		return
	size = widget.instance.size()
	# An odd pixmap width or height left a row or column of garbage pixels on the edge (Vu+ Uno 4K SE,
	# HD skin): decode into the even size below, the widget keeps the pixel transparent.
	width, height = size.width() & ~1, size.height() & ~1
	keepAspect = 0 if oneMissingPixel(filename, width, height) else 1
	load.setPara((width, height, 1, keepAspect, False, 1, "#00000000"))
	if load.startDecode(filename) and tries:
		# 1: still decoding the previous picture (ePicLoad then drops both: the running one's callback
		# and this request) or an unknown format. Try again shortly, a limited number of times.
		from enigma import eTimer
		timer = eTimer()
		timer.callback.append(lambda: decodeInto(load, widget, filename, tries - 1))
		timer.start(50, True)
		_decodeRetries[id(load)] = timer
	else:
		_decodeRetries.pop(id(load), None)


def loadPixmap(path):
	# Load a PNG/JPEG into a pixmap for list entries; None if the image can't load it.
	try:
		if path.lower().endswith((".jpg", ".jpeg")):
			from enigma import loadJPG
			return loadJPG(path)
		from enigma import loadPNG
		return loadPNG(path)
	except Exception:
		pass
	try:
		from Tools.LoadPixmap import LoadPixmap
		return LoadPixmap(path=path, cached=False)
	except Exception:
		return None


def darkenImage(src, dst, brightness=0.35):
	# Darken a backdrop so text stays readable on top of it. Runs in a worker thread.
	# Needs Pillow; without it the backdrop is simply not shown.
	try:
		from PIL import Image, ImageEnhance
	except Exception:
		return False
	try:
		with Image.open(src) as im:  # Closes the source file at once.
			img = im.convert("RGB")
		ImageEnhance.Brightness(img).enhance(brightness).save(dst, "JPEG", quality=85)
		return True
	except Exception as e:
		print("[IMDb] darkenImage failed:", str(e))
		return False
