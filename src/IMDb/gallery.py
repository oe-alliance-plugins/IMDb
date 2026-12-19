# -*- coding: UTF-8 -*-
# Image gallery (posters / stills), full-screen image viewer and video gallery.
# Same full-screen look as the rest of the plugin (layout.py), scaled to any desktop.
from json import dumps

from enigma import ePicLoad, eServiceReference

from Components.ActionMap import HelpableActionMap
from Components.Label import Label
from Components.Pixmap import Pixmap
from Screens.HelpMenu import HelpableScreen
from Screens.Screen import Screen

from . import _
from .extras import fetchInThread
from .layout import C_BG, C_DIM, C_SEL, C_TEXT, fitUrl, pluginFile, screenSkin
from .ui import arrowActions, downloadPage, get, safeRemove

COLS, ROWS = 3, 2
CELLS = COLS * ROWS
# Cell geometry on the 1920x1080 base (scaled by screenSkin).
CELL_X, CELL_Y, CELL_W, CELL_H, GAP_X, GAP_Y = 80, 150, 585, 370, 0, 10


def gridSkin(name, captions):
	body = []
	imgH = CELL_H - 20 - (60 if captions else 0)
	for i in range(CELLS):
		x = CELL_X + (i % COLS) * (CELL_W + GAP_X)
		y = CELL_Y + (i // COLS) * (CELL_H + GAP_Y)
		body.append('<widget name="sel%d" position="%d,%d" size="%d,%d" backgroundColor="%s" zPosition="1" />' % (i, x, y, CELL_W, CELL_H, C_SEL))
		body.append('<widget name="thumb%d" position="%d,%d" size="%d,%d" alphatest="on" zPosition="2" />' % (i, x + 10, y + 10, CELL_W - 20, imgH))
		if captions:
			body.append('<widget name="caption%d" position="%d,%d" size="%d,54" font="Regular;30" halign="center" valign="center" foregroundColor="%s" backgroundColor="%s" transparent="1" zPosition="3" />' % (i, x + 5, y + 10 + imgH + 4, CELL_W - 10, C_TEXT, C_BG))
	body.append('<widget name="empty" position="80,440" size="1760,80" font="Regular;36" halign="center" valign="center" foregroundColor="%s" backgroundColor="%s" transparent="1" zPosition="3" />' % (C_DIM, C_BG))
	return screenSkin(name, "\n".join(body), menu=False)


class IMDbGrid(Screen, HelpableScreen):
	# 3x2 thumbnail grid: arrows move, P+/P- change page, OK opens the selected item.
	captions = False

	def __init__(self, session, title):
		Screen.__init__(self, session)
		HelpableScreen.__init__(self)
		self.skinName = self.__class__.__name__
		self.skin = gridSkin(self.__class__.__name__, self.captions)
		self.setTitle(title)
		self.entries = []
		self.index = 0
		self.page = -1
		self.isClosed = False
		self.loads = []
		self.files = set()
		for i in range(CELLS):
			self["sel%d" % i] = Label("")
			self["thumb%d" % i] = Pixmap()
			if self.captions:
				self["caption%d" % i] = Label("")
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
		self["actionsColor"] = HelpableActionMap(self, "ColorActions", {
			"red": (self.close, _("Close")),
			"green": (self.openItem, _("Open the selected item")),
			"yellow": (self.yellow, _("Show posters")),
			"blue": (self.blue, _("Show stills")),
		}, -2)
		self["actionsDir"] = arrowActions(self, {"up": lambda: self.moveCursor(-COLS), "down": lambda: self.moveCursor(COLS), "left": lambda: self.moveCursor(-1), "right": lambda: self.moveCursor(1)})
		self["actionsChannel"] = HelpableActionMap(self, "ChannelSelectBaseActions", {
			"nextBouquet": (lambda: self.moveCursor(CELLS), _("Next page")),
			"prevBouquet": (lambda: self.moveCursor(-CELLS), _("Previous page")),
		}, -2)
		self.onClose.append(self.cleanup)

	def cleanup(self):
		self.isClosed = True
		safeRemove(*self.files)

	def yellow(self):
		pass

	def blue(self):
		pass

	def setItems(self, items):
		self.entries = items
		self.index = 0
		self.page = -1
		self["empty"].setText("" if items else _("Nothing found."))
		self.refreshGrid()

	def moveCursor(self, step):
		if not self.entries:
			return
		target = self.index + step
		if abs(step) == 1:
			target %= len(self.entries)
		self.index = max(0, min(len(self.entries) - 1, target))
		self.refreshGrid()

	def refreshGrid(self):
		page = self.index // CELLS
		for i in range(CELLS):
			if i == self.index % CELLS and self.entries:
				self["sel%d" % i].show()
			else:
				self["sel%d" % i].hide()
		if page != self.page:
			self.page = page
			self.loadPage()
		self.updateStatus()

	def updateStatus(self):
		if self.entries:
			pages = (len(self.entries) + CELLS - 1) // CELLS
			self["statusbar"].setText("%s %d/%d  (%s %d/%d)" % (self.itemName(self.entries[self.index]), self.index + 1, len(self.entries), _("Page"), self.page + 1, pages))
		else:
			self["statusbar"].setText("")

	def itemName(self, item):
		return ""

	def loadPage(self):
		page = self.page
		for i in range(CELLS):
			n = page * CELLS + i
			widget = self["thumb%d" % i]
			if widget.instance:
				widget.instance.setPixmap(None)
			if self.captions:
				self["caption%d" % i].setText("")
			if n >= len(self.entries):
				widget.hide()
				continue
			widget.show()
			item = self.entries[n]
			if self.captions:
				self["caption%d" % i].setText(item.get("caption") or "")
			url = item.get("thumb")
			if not url or not widget.instance:
				self.decode(i, pluginFile("no_poster.png"))
				continue
			size = widget.instance.size()
			filename = "/tmp/imdb-grid-%d-%d.jpg" % (id(self) % 100000, i)
			self.files.add(filename)
			downloadPage(fitUrl(url, item.get("width"), item.get("height"), size.width(), size.height()), filename).addCallback(
				self.gotThumb, i, page, filename).addErrback(lambda failure, i=i: self.decode(i, pluginFile("no_poster.png")))

	def gotThumb(self, failed, cell, page, filename):
		if self.isClosed or page != self.page:
			return
		self.decode(cell, pluginFile("no_poster.png") if failed else filename)

	def decode(self, cell, filename):
		widget = self["thumb%d" % cell]
		if self.isClosed or not widget.instance:
			return
		size = widget.instance.size()
		self.loads[cell].setPara((size.width(), size.height(), 1, 1, False, 1, "#00000000"))
		self.loads[cell].startDecode(filename)

	def paintCell(self, cell):
		ptr = self.loads[cell].getData()
		widget = self["thumb%d" % cell]
		if ptr is not None and widget.instance and not self.isClosed:
			widget.instance.setPixmap(ptr)

	def openItem(self):
		pass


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

	def start(self):
		if self.preloaded is not None:
			self.gotImages(self.preloaded)
		else:
			self.download()

	def download(self):
		tid = dumps(self.titleId)
		queries = ["""query { title(id: %s) { images(first: %d) { total edges { node { url width height%s } } } } }""" % (tid, first, extra)
			for first, extra in ((250, " caption { plainText }"), (100, ""))]

		def accept(data):
			images = []
			for edge in get(data, ("title", "images", "edges"), []) or []:
				n = get(edge, "node", {})
				if get(n, "url") and get(n, "width") and get(n, "height"):
					images.append({"url": n["url"], "width": n["width"], "height": n["height"], "caption": get(n, ("caption", "plainText"))})
			return images or None
		fetchInThread(queries, self.headers, accept).addCallback(lambda images: self.gotImages(images or []))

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

	def yellow(self):
		self.showKind("posters")

	def blue(self):
		self.showKind("stills")

	def itemName(self, item):
		return _("Poster") if self.kind == "posters" else _("Still")

	def openItem(self):
		if self.entries:
			self.session.open(IMDbImageViewer, self.entries, self.index, self.itemName(None))


class IMDbImageViewer(Screen, HelpableScreen):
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
		self.file = "/tmp/imdb-view-%d.jpg" % (id(self) % 100000)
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
		self["actionsDir"] = arrowActions(self, {"left": self.prev, "right": self.next, "up": self.prev, "down": self.next})
		self.onClose.append(self.cleanup)
		self.onLayoutFinish.append(self.showImage)

	def cleanup(self):
		self.isClosed = True
		safeRemove(self.file)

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
		downloadPage(fitUrl(item["url"], item["width"], item["height"], size.width(), size.height()), self.file).addCallback(
			self.gotImage, index).addErrback(lambda failure: None)

	def gotImage(self, failed, index):
		if failed or self.isClosed or index != self.index:
			return
		size = self["image"].instance.size()
		self.load.setPara((size.width(), size.height(), 1, 1, False, 1, "#00000000"))
		self.load.startDecode(self.file)

	def paint(self, picInfo=None):
		ptr = self.load.getData()
		if ptr is not None and self["image"].instance and not self.isClosed:
			self["image"].instance.setPixmap(ptr)


class IMDbVideoGallery(IMDbGrid):
	captions = True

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
				urls = [v["url"] for v in get(n, "playbackURLs", []) or [] if get(v, "url")]
				if not urls:
					continue
				url = sorted(urls, key=lambda u: 1 if ".m3u8" in u else 2 if ".mp4" in u else 3)[0]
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
