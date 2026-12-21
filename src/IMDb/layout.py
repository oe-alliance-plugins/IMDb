# -*- coding: UTF-8 -*-
# Helpers for the plugin's own screens.
# Skins here are drawn for 1920x1080 and scaled to the desktop at run time,
# so the same screens work on HD (1280), FHD (1920), WQHD (2560) and UHD (3840).
from re import sub

from Tools.Directories import SCOPE_PLUGINS, resolveFilename

BASE_WIDTH = 1920.0


def factor():
	try:
		from enigma import getDesktop
		return getDesktop(0).size().width() / BASE_WIDTH
	except Exception:
		return 1.0


def s(value):
	# Scale one 1920-based length to the desktop.
	return round(value * factor())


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
	skin = sub(r'\b(position|size|itemHeight|scrollbarWidth|borderWidth|scrollbarSliderBorderWidth)="([^"]+)"', scaleValues, skin)
	return sub(r'font="(\w+);(\d+)"', lambda m: 'font="%s;%d"' % (m.group(1), max(10, round(int(m.group(2)) * f))), skin)


def pluginFile(name):
	return resolveFilename(SCOPE_PLUGINS, "Extensions/IMDb/" + name)


def yearRange(year, endYear):
	# "2008" or "2008-2013" (a series that ended in its first year shows one year).
	return "%s-%s" % (year, endYear) if endYear and endYear != year else str(year)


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
