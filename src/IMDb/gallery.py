# -*- coding: UTF-8 -*-
# Image gallery (posters / stills), full-screen image viewer and video gallery.
# Same full-screen look as the rest of the plugin (layout.py), scaled to any desktop.
from itertools import count
from json import dumps

from enigma import ePicLoad, eServiceReference

from Components.ActionMap import HelpableActionMap
from Components.Label import Label
from Components.Pixmap import Pixmap
from Screens.HelpMenu import HelpableScreen
from Screens.Screen import Screen

from . import _
from .extras import fetchInThread, fetchTitleImages
from .layout import C_BG, C_DIM, C_SEL, C_TEXT, decodeInto, fitUrl, imdbImageUrl, pluginFile, screenSkin
from .ui import bestPlaybackUrl, downloadPage, get, safeRemove

# Grid geometry on the 1920x1080 base (scaled by screenSkin): columns, rows, origin, cell size, gaps,
# caption lines under the image (0, 1 = title, 2 = title + smaller second line).
GALLERY = {"cols": 3, "rows": 2, "x": 80, "y": 150, "w": 585, "h": 370, "gapX": 0, "gapY": 10, "lines": 0}
SCREEN_IDS = count(1)  # Unique part of the temp file names (nested grids and viewers run at the same time).


def gridSkin(name, g, keys):
	body = []
	textH = {0: 0, 1: 60, 2: 96}[g["lines"]]
	imgH = g["h"] - 20 - textH
	for i in range(g["cols"] * g["rows"]):
		x = g["x"] + (i % g["cols"]) * (g["w"] + g["gapX"])
		y = g["y"] + (i // g["cols"]) * (g["h"] + g["gapY"])
		body.append('<widget name="sel%d" position="%d,%d" size="%d,%d" backgroundColor="%s" zPosition="1" />' % (i, x, y, g["w"], g["h"], C_SEL))
		body.append('<widget name="thumb%d" position="%d,%d" size="%d,%d" alphatest="on" zPosition="2" />' % (i, x + 10, y + 10, g["w"] - 20, imgH))
		if g["lines"]:
			font = 30 if g["lines"] == 1 else 26
			body.append('<widget name="caption%d" position="%d,%d" size="%d,%d" font="Regular;%d" halign="center" valign="center" foregroundColor="%s" backgroundColor="%s" transparent="1" zPosition="3" />' % (i, x + 5, y + 10 + imgH + 4, g["w"] - 10, 52 if g["lines"] == 1 else 38, font, C_TEXT, C_BG))
		if g["lines"] == 2:
			body.append('<widget name="sub%d" position="%d,%d" size="%d,40" font="Regular;22" halign="center" valign="top" foregroundColor="%s" backgroundColor="%s" transparent="1" zPosition="3" />' % (i, x + 5, y + 10 + imgH + 44, g["w"] - 10, C_DIM, C_BG))
	body.append('<widget name="empty" position="80,440" size="1760,80" font="Regular;36" halign="center" valign="center" foregroundColor="%s" backgroundColor="%s" transparent="1" zPosition="3" />' % (C_DIM, C_BG))
	return screenSkin(name, "\n".join(body), keys=keys, menu=False)


class IMDbGrid(Screen, HelpableScreen):
	# enigma2 clears the instance dict when a screen closes: late callbacks then see this class value.
	isClosed = True
	# Thumbnail grid: arrows move, P+/P- change page (like a list: P+ = previous page), OK opens the item.
	grid = GALLERY
	keyColours = ("red", "green", "yellow", "blue")

	def __init__(self, session, title):
		Screen.__init__(self, session)
		HelpableScreen.__init__(self)
		self.skinName = self.__class__.__name__
		self.cols, self.cells = self.grid["cols"], self.grid["cols"] * self.grid["rows"]
		self.lines = self.grid["lines"]
		self.skin = gridSkin(self.__class__.__name__, self.grid, self.keyColours)
		self.setTitle(title)
		self.entries = []
		self.index = 0
		self.page = -1
		self.generation = 0  # Counts loadPage() calls; late downloads of an older page are dropped.
		self.screenId = next(SCREEN_IDS)
		self.isClosed = False
		self.loads = []
		self.files = set()
		for i in range(self.cells):
			self["sel%d" % i] = Label("")
			self["thumb%d" % i] = Pixmap()
			if self.lines:
				self["caption%d" % i] = Label("")
			if self.lines == 2:
				self["sub%d" % i] = Label("")
			load = ePicLoad()
			load.PictureData.get().append(lambda picInfo=None, i=i: self.paintCell(i))
			self.loads.append(load)
		self["empty"] = Label(_("Loading..."))
		self["statusbar"] = Label("")
		self["key_red"] = Label(_("Close"))
		self["key_green"] = Label(_("View"))
		self["key_yellow"] = Label("")
		self["key_blue"] = Label("")
		self["actionsOk"] = HelpableActionMap(self, "OkCancelActions", {
			"cancel": (self.close, _("Close")),
			"ok": (self.openItem, _("Open the selected item")),
		}, -2)
		colours = {
			"red": (self.close, _("Close")),
			"green": (self.openItem, _("Open the selected item")),
		}
		colours.update(self.colourKeys())
		self["actionsColor"] = HelpableActionMap(self, "ColorActions", colours, -2)
		self["actionsDir"] = HelpableActionMap(self, "DirectionActions", {
			"up": (lambda: self.moveCursor(-self.cols), _("Move the selection")),
			"down": (lambda: self.moveCursor(self.cols), _("Move the selection")),
			"left": (lambda: self.moveCursor(-1), _("Move the selection")),
			"right": (lambda: self.moveCursor(1), _("Move the selection")),
		}, -2)
		self["actionsChannel"] = HelpableActionMap(self, "ChannelSelectBaseActions", {
			"nextBouquet": (lambda: self.moveCursor(-self.cells), _("Previous page")),
			"prevBouquet": (lambda: self.moveCursor(self.cells), _("Next page")),
		}, -2)
		self.onClose.append(self.cleanup)

	def cleanup(self):
		self.isClosed = True
		safeRemove(*self.files)

	def colourKeys(self):
		# Yellow / blue of the subclass, with their help texts (translated when the screen opens).
		return {}

	def setItems(self, items):
		self.entries = items
		self.index = 0
		self.page = -1
		self["empty"].setText("" if items else _("Nothing found."))
		self.refreshGrid()

	def moveCursor(self, step):
		if not self.entries:
			return
		last = len(self.entries) - 1
		target = self.index + step
		if abs(step) == 1:  # Left / right wrap around.
			target %= len(self.entries)
		elif abs(step) == self.cols:  # Up / down: stay put without a row there; a shorter last row takes its last cell.
			if target < 0 or target // self.cols > last // self.cols:
				return
		self.index = max(0, min(last, target))
		self.refreshGrid()

	def refreshGrid(self):
		page = self.index // self.cells
		for i in range(self.cells):
			if i == self.index % self.cells and self.entries:
				self["sel%d" % i].show()
			else:
				self["sel%d" % i].hide()
		if page != self.page:
			self.page = page
			self.loadPage()
		self.updateStatus()

	def updateStatus(self):
		if self.entries:
			pages = (len(self.entries) + self.cells - 1) // self.cells
			self["statusbar"].setText("%s %d/%d  (%s %d/%d)" % (self.itemName(self.entries[self.index]), self.index + 1, len(self.entries), _("Page"), self.page + 1, pages))
		else:
			self["statusbar"].setText("")

	def itemName(self, item):
		return ""

	def loadPage(self):
		page = self.page
		self.generation += 1
		generation = self.generation
		safeRemove(*self.files)  # The previous page's thumbnails (a late download removes its own file).
		self.files.clear()
		for i in range(self.cells):
			n = page * self.cells + i
			widget = self["thumb%d" % i]
			if widget.instance:
				widget.instance.setPixmap(None)
			if self.lines:
				self["caption%d" % i].setText("")
			if self.lines == 2:
				self["sub%d" % i].setText("")
			if n >= len(self.entries):
				widget.hide()
				continue
			widget.show()
			item = self.entries[n]
			if self.lines:
				self["caption%d" % i].setText(item.get("caption") or "")
			if self.lines == 2:
				self["sub%d" % i].setText(item.get("sub") or "")
			url = item.get("thumb")
			if not url or not widget.instance:
				self.decode(i, pluginFile("no_poster.png"))
				continue
			size = widget.instance.size()
			filename = "/tmp/imdb-grid-%d-%d-%d.jpg" % (self.screenId, generation, i)
			self.files.add(filename)
			downloadPage(self.thumbUrl(item, size.width(), size.height()), filename).addCallbacks(
				self.gotThumb, self.gotThumb, callbackArgs=(i, generation, filename), errbackArgs=(i, generation, filename))

	def thumbUrl(self, item, width, height):
		return fitUrl(item["thumb"], item.get("width"), item.get("height"), width, height)

	def gotThumb(self, failed, cell, generation, filename):
		# Callback and errback (failed is then the Failure); late answers of an older page or list are dropped.
		if self.isClosed or generation != self.generation:
			safeRemove(filename)
			return
		self.decode(cell, pluginFile("no_poster.png") if failed else filename)

	def decode(self, cell, filename):
		widget = self["thumb%d" % cell]
		if self.isClosed or not widget.instance:
			return
		decodeInto(self.loads[cell], widget, filename)

	def paintCell(self, cell):
		ptr = self.loads[cell].getData()
		widget = self["thumb%d" % cell]
		if ptr is not None and widget.instance and not self.isClosed:
			widget.instance.setPixmap(ptr)

	def openItem(self):
		pass  # OK on a cell: each gallery opens its own item (image viewer, player, person).


class IMDbImageGallery(IMDbGrid):
	def __init__(self, session, titleId, titleName, headers, images=None):
		IMDbGrid.__init__(self, session, _("Image gallery") + ": " + titleName)
		self.titleId = titleId
		self.headers = headers
		self.all = []
		self.kind = None
		self["key_yellow"].setText(_("Posters"))
		self["key_blue"].setText(_("Stills"))
		# Only bound methods here: openATV runs anything else in onLayoutFinish as code text (exec).
		self.preloaded = images
		self.onLayoutFinish.append(self.start)

	def colourKeys(self):
		return {
			"yellow": (lambda: self.showKind("posters"), _("Show posters")),
			"blue": (lambda: self.showKind("stills"), _("Show stills")),
		}

	def start(self):
		if self.preloaded is not None:
			self.gotImages(self.preloaded)
		else:
			self.download()

	def download(self):
		fetchTitleImages(self.titleId, self.headers).addCallback(lambda images: self.gotImages(images or []))

	def gotImages(self, images):
		if self.isClosed:
			return
		self.all = [dict(image, thumb=image["url"]) for image in images]
		stills = [i for i in self.all if i["width"] >= i["height"]]
		self.showKind("stills" if stills else "posters")

	def showKind(self, kind):
		self.kind = kind
		if kind == "posters":
			items = [i for i in self.all if i["height"] > i["width"]]
		else:
			items = [i for i in self.all if i["width"] >= i["height"]]
		self.setItems(items)

	def itemName(self, item):
		return _("Poster") if self.kind == "posters" else _("Still")

	def openItem(self):
		if self.entries:
			self.session.open(IMDbImageViewer, self.entries, self.index, self.itemName(None))


class IMDbImageViewer(Screen, HelpableScreen):
	# enigma2 clears the instance dict when a screen closes: late callbacks then see this class value.
	isClosed = True

	def __init__(self, session, items, index, kind):
		Screen.__init__(self, session)
		HelpableScreen.__init__(self)
		self.skinName = "IMDbImageViewer"
		self.skin = screenSkin("IMDbImageViewer", '<widget name="image" position="80,140" size="1760,770" alphatest="on" zPosition="2" />', keys=("red", "green"), menu=False)
		self.setTitle(_("Full view"))
		self.entries = items
		self.index = index
		self.kind = kind
		self.isClosed = False
		self.screenId = next(SCREEN_IDS)
		self.files = set()
		self["image"] = Pixmap()
		self["statusbar"] = Label("")
		self["key_red"] = Label(_("Close"))
		self["key_green"] = Label(_("Next"))
		self.load = ePicLoad()
		self.load.PictureData.get().append(self.paint)
		self["actionsOk"] = HelpableActionMap(self, "OkCancelActions", {
			"cancel": (self.close, _("Close")),
			"ok": (self.next, _("Next image")),
		}, -2)
		self["actionsColor"] = HelpableActionMap(self, "ColorActions", {
			"red": (self.close, _("Close")),
			"green": (self.next, _("Next image")),
		}, -2)
		self["actionsDir"] = HelpableActionMap(self, "DirectionActions", {
			"left": (self.prev, _("Previous image")),
			"right": (self.next, _("Next image")),
			"up": (self.prev, _("Previous image")),
			"down": (self.next, _("Next image")),
		}, -2)
		self.onClose.append(self.cleanup)
		self.onLayoutFinish.append(self.showImage)

	def cleanup(self):
		self.isClosed = True
		safeRemove(*self.files)

	def prev(self):
		self.index = (self.index - 1) % len(self.entries)
		self.showImage()

	def next(self):
		self.index = (self.index + 1) % len(self.entries)
		self.showImage()

	def showImage(self):
		item = self.entries[self.index]
		size = self["image"].instance.size()
		status = "%s %d/%d - %dx%d" % (self.kind, self.index + 1, len(self.entries), item["width"], item["height"])
		if item.get("caption"):
			status = item["caption"][:80] + "  |  " + status
		self["statusbar"].setText(status)
		index = self.index
		filename = "/tmp/imdb-view-%d-%d.jpg" % (self.screenId, index)
		safeRemove(*self.files)  # Only the shown image stays in /tmp.
		self.files = {filename}
		downloadPage(fitUrl(item["url"], item["width"], item["height"], size.width(), size.height()), filename).addCallbacks(
			self.gotImage, self.gotImage, callbackArgs=(index, filename), errbackArgs=(index, filename))

	def gotImage(self, failed, index, filename):
		# Callback and errback: a failed image shows the placeholder instead of keeping the previous one.
		if self.isClosed:
			safeRemove(filename)
			return
		if index != self.index:
			safeRemove(filename)
			return
		if self["image"].instance:
			decodeInto(self.load, self["image"], pluginFile("no_poster.png") if failed else filename)

	def paint(self, picInfo=None):
		if self.isClosed:
			return
		ptr = self.load.getData()
		if ptr is not None and self["image"].instance:
			self["image"].instance.setPixmap(ptr)


class IMDbVideoGallery(IMDbGrid):
	grid = dict(GALLERY, lines=1)
	keyColours = ("red", "green")

	def __init__(self, session, titleId, titleName, headers, videos=None):
		IMDbGrid.__init__(self, session, _("Video gallery") + ": " + titleName)
		self.titleId = titleId
		self.titleName = titleName
		self.headers = headers
		self.fallback = videos or []  # (label, title, url) from the details page: used if the gallery query fails.
		self["key_green"].setText(_("Play"))
		self.onLayoutFinish.append(self.download)

	def download(self):
		tid = dumps(self.titleId)
		node = """id
            name { value }
            description { value }
            contentType { displayName { value } }
            runtime { value }
            playbackURLs { url }%s"""
		queries = ["""query { title(id: %s) { primaryVideos%s { edges { node { %s } } } } }""" % (tid, args, node % extra)
			for args, extra in (("(first: 50)", "\n            thumbnail { url width height }"), ("", "\n            thumbnail { url width height }"), ("", ""))]

		def accept(data):
			videos = []
			for edge in get(data, ("title", "primaryVideos", "edges"), []) or []:
				n = get(edge, "node", {})
				url = bestPlaybackUrl(n)
				if not url:
					continue
				name = get(n, ("name", "value")) or get(n, ("contentType", "displayName", "value")) or _("Video")
				runtime = get(n, ("runtime", "value"), 0) or 0
				videos.append({
					"caption": name, "url": url, "runtime": runtime,
					"thumb": get(n, ("thumbnail", "url")), "width": get(n, ("thumbnail", "width")), "height": get(n, ("thumbnail", "height")),
				})
			return videos or None
		fetchInThread(queries, self.headers, accept).addCallback(self.gotVideos)

	def gotVideos(self, videos):
		if self.isClosed:
			return
		if not videos:
			# No gallery data: offer the videos the details page already had (without thumbnails).
			videos = [{"caption": label.strip(), "url": url, "runtime": 0} for label, title, url in self.fallback if "&suburi=" not in url]
		self.setItems(videos)

	def itemName(self, item):
		runtime = item.get("runtime") or 0
		return _("Video") + (" (%d:%02d)" % (runtime // 60, runtime % 60) if runtime else "")

	def openItem(self):
		if self.entries:
			from .ui import IMDbPlayer
			item = self.entries[self.index]
			ref = eServiceReference(4097, 0, item["url"])
			ref.setName("%s - %s" % (self.titleName, item["caption"]))
			self.session.open(IMDbPlayer, ref)


class IMDbCastGrid(IMDbGrid):
	# Cast & crew as photo cards: name and role under each photo. Yellow = cast, blue = crew, OK = person.
	grid = {"cols": 6, "rows": 2, "x": 80, "y": 140, "w": 290, "h": 386, "gapX": 4, "gapY": 5, "lines": 2}

	def __init__(self, session, titleName, people, headers):
		IMDbGrid.__init__(self, session, _("Cast & crew") + ": " + titleName)
		self.people = people  # [{"id", "caption" (name), "sub" (role), "thumb", "width", "height", "kind": "cast"/"crew"}]
		self.headers = headers
		self.kind = None
		self["key_green"].setText(_("Details"))
		self["key_yellow"].setText(_("Cast") if any(p["kind"] == "cast" for p in people) else "")
		self["key_blue"].setText(_("Crew") if any(p["kind"] == "crew" for p in people) else "")
		self.onLayoutFinish.append(self.start)

	def colourKeys(self):
		return {
			"yellow": (lambda: self.showKind(None if self.kind == "cast" else "cast"), _("Cast")),
			"blue": (lambda: self.showKind(None if self.kind == "crew" else "crew"), _("Crew")),
		}

	def start(self):
		self.showKind(None)

	def showKind(self, kind):
		self.kind = kind
		self.setItems([p for p in self.people if kind is None or p["kind"] == kind])

	def itemName(self, item):
		return item.get("caption") or ""

	def thumbUrl(self, item, width, height):
		# Fill the card, cropping from the top so the face stays in the picture.
		return imdbImageUrl(item["thumb"], width, height, crop=(item.get("width"), item.get("height")), top=True)

	def openItem(self):
		if self.entries:
			from .extras import IMDbPerson  # Loaded only when a person is opened.
			person = self.entries[self.index]
			self.session.open(IMDbPerson, person["id"], person["caption"], headers=self.headers)
