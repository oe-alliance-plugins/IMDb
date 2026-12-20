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
from .extras import fetch_in_thread
from .layout import C_BG, C_DIM, C_SEL, C_TEXT, fit_url, imdb_image_url, plugin_file, screen_skin
from .ui import arrow_actions, downloadPage, get, safeRemove, stream_rank

NO_IMAGE = "no_poster.png"  # Placeholder for missing or failed thumbnails.

# Widget names of the grid cells (index appended).
W_SEL, W_THUMB, W_CAPTION, W_SUB = "sel", "thumb", "caption", "sub"


def cell_name(kind, index):
	# Widget name of one grid cell, e.g. cell_name(W_THUMB, 3) -> "thumb3".
	return "{}{}".format(kind, index)

# Grid geometry on the 1920x1080 base (scaled by screen_skin): columns, rows, origin, cell size, gaps,
# caption lines under the image (0, 1 = title, 2 = title + smaller second line).
GALLERY = {"cols": 3, "rows": 2, "x": 80, "y": 150, "w": 585, "h": 370, "gapX": 0, "gapY": 10, "lines": 0}


def grid_skin(name, g):
	body = []
	text_h = {0: 0, 1: 60, 2: 96}[g["lines"]]
	img_h = g["h"] - 20 - text_h
	cols = max(1, g["cols"])
	for i in range(cols * max(1, g["rows"])):
		row, col = divmod(i, cols)
		x = g["x"] + col * (g["w"] + g["gapX"])
		y = g["y"] + row * (g["h"] + g["gapY"])
		body.append('<widget name="%s" position="%d,%d" size="%d,%d" backgroundColor="%s" zPosition="1" />' % (cell_name(W_SEL, i), x, y, g["w"], g["h"], C_SEL))
		body.append('<widget name="%s" position="%d,%d" size="%d,%d" alphatest="on" zPosition="2" />' % (cell_name(W_THUMB, i), x + 10, y + 10, g["w"] - 20, img_h))
		if g["lines"]:
			font, caption_h = (30, 52) if g["lines"] == 1 else (26, 38)
			body.append('<widget name="%s" position="%d,%d" size="%d,%d" font="Regular;%d" halign="center" valign="center" foregroundColor="%s" backgroundColor="%s" transparent="1" zPosition="3" />' % (cell_name(W_CAPTION, i), x + 5, y + 10 + img_h + 4, g["w"] - 10, caption_h, font, C_TEXT, C_BG))
		if g["lines"] == 2:
			body.append('<widget name="%s" position="%d,%d" size="%d,40" font="Regular;22" halign="center" valign="top" foregroundColor="%s" backgroundColor="%s" transparent="1" zPosition="3" />' % (cell_name(W_SUB, i), x + 5, y + 10 + img_h + 44, g["w"] - 10, C_DIM, C_BG))
	body.append('<widget name="empty" position="80,440" size="1760,80" font="Regular;36" halign="center" valign="center" foregroundColor="%s" backgroundColor="%s" transparent="1" zPosition="3" />' % (C_DIM, C_BG))
	return screen_skin(name, "\n".join(body), menu=False)


class IMDbGrid(Screen, HelpableScreen):
	# Thumbnail grid: arrows move, P+/P- change page, OK opens the selected item.
	grid = GALLERY

	def __init__(self, session, title):
		Screen.__init__(self, session)
		HelpableScreen.__init__(self)
		self.skinName = self.__class__.__name__
		# At least one column and one row, so page arithmetic never divides by zero.
		self.cols = max(1, self.grid["cols"])
		self.cells = self.cols * max(1, self.grid["rows"])
		self.lines = self.grid["lines"]
		self.skin = grid_skin(self.__class__.__name__, self.grid)
		self.setTitle(title)
		self.entries = []
		self.index = 0
		self.page = -1
		self.isClosed = False
		self.loads = []
		self.files = set()
		for i in range(self.cells):
			self[cell_name(W_SEL, i)] = Label("")
			self[cell_name(W_THUMB, i)] = Pixmap()
			if self.lines:
				self[cell_name(W_CAPTION, i)] = Label("")
			if self.lines == 2:
				self[cell_name(W_SUB, i)] = Label("")
			load = ePicLoad()
			load.PictureData.get().append(lambda pic_info=None, i=i: self.paintCell(i))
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
		self["actionsDir"] = arrow_actions({"up": lambda: self.moveCursor(-self.cols), "down": lambda: self.moveCursor(self.cols), "left": lambda: self.moveCursor(-1), "right": lambda: self.moveCursor(1)})
		self["actionsChannel"] = HelpableActionMap(self, "ChannelSelectBaseActions", {
			"nextBouquet": (lambda: self.moveCursor(self.cells), _("Next page")),
			"prevBouquet": (lambda: self.moveCursor(-self.cells), _("Previous page")),
		}, -2)
		self.onClose.append(self.cleanup)

	def cleanup(self):
		self.isClosed = True
		safeRemove(*self.files)

	def yellow(self):
		# Nothing to filter in a plain grid; galleries with kinds of items override this.
		pass

	def blue(self):
		# Nothing to filter in a plain grid; galleries with kinds of items override this.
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
		cells = self.cells or 1  # Never zero (see __init__); explicit for static analysis.
		page, selected = divmod(self.index, cells)
		for i in range(cells):
			if i == selected and self.entries:
				self[cell_name(W_SEL, i)].show()
			else:
				self[cell_name(W_SEL, i)].hide()
		if page != self.page:
			self.page = page
			self.loadPage()
		self.updateStatus()

	def updateStatus(self):
		if self.entries:
			cells = self.cells or 1
			pages = (len(self.entries) + cells - 1) // cells
			self["statusbar"].setText("%s %d/%d  (%s %d/%d)" % (self.itemName(self.entries[self.index]), self.index + 1, len(self.entries), _("Page"), self.page + 1, pages))
		else:
			self["statusbar"].setText("")

	def itemName(self, item):
		# Plain grids show no name in the status line; subclasses override this.
		return ""

	def loadPage(self):
		page = self.page
		for i in range(self.cells):
			n = page * self.cells + i
			widget = self[cell_name(W_THUMB, i)]
			if widget.instance:
				widget.instance.setPixmap(None)
			if self.lines:
				self[cell_name(W_CAPTION, i)].setText("")
			if self.lines == 2:
				self[cell_name(W_SUB, i)].setText("")
			if n >= len(self.entries):
				widget.hide()
				continue
			widget.show()
			item = self.entries[n]
			if self.lines:
				self[cell_name(W_CAPTION, i)].setText(item.get("caption") or "")
			if self.lines == 2:
				self[cell_name(W_SUB, i)].setText(item.get("sub") or "")
			url = item.get("thumb")
			if not url or not widget.instance:
				self.decode(i, plugin_file(NO_IMAGE))
				continue
			size = widget.instance.size()
			filename = "/tmp/imdb-grid-%d-%d.jpg" % (id(self) % 100000, i)
			self.files.add(filename)
			downloadPage(self.thumbUrl(item, size.width(), size.height()), filename).addCallback(
				self.gotThumb, i, page, filename).addErrback(lambda failure, i=i: self.decode(i, plugin_file(NO_IMAGE)))

	def thumbUrl(self, item, width, height):
		return fit_url(item["thumb"], item.get("width"), item.get("height"), width, height)

	def gotThumb(self, failed, cell, page, filename):
		if self.isClosed or page != self.page:
			return
		self.decode(cell, plugin_file(NO_IMAGE) if failed else filename)

	def decode(self, cell, filename):
		widget = self[cell_name(W_THUMB, cell)]
		if self.isClosed or not widget.instance:
			return
		size = widget.instance.size()
		self.loads[cell].setPara((size.width(), size.height(), 1, 1, False, 1, "#00000000"))
		self.loads[cell].startDecode(filename)

	def paintCell(self, cell):
		ptr = self.loads[cell].getData()
		widget = self[cell_name(W_THUMB, cell)]
		if ptr is not None and widget.instance and not self.isClosed:
			widget.instance.setPixmap(ptr)

	def openItem(self):
		# What OK opens depends on the gallery: each subclass overrides this.
		pass


class IMDbImageGallery(IMDbGrid):
	def __init__(self, session, title_id, title_name, headers, images=None):
		IMDbGrid.__init__(self, session, _("Image gallery") + ": " + title_name)
		self.titleId = title_id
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
		fetch_in_thread(queries, self.headers, accept).addCallback(lambda images: self.gotImages(images or []))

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
		self.skin = screen_skin("IMDbImageViewer", '<widget name="image" position="80,140" size="1760,770" alphatest="on" zPosition="2" />', keys=("red", "green"), menu=False)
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
		self["actionsDir"] = arrow_actions({"left": self.prev, "right": self.next, "up": self.prev, "down": self.next})
		self.onClose.append(self.cleanup)
		self.onLayoutFinish.append(self.showImage)

	def cleanup(self):
		self.isClosed = True
		safeRemove(self.file)

	def prev(self):
		if not self.entries:
			return
		self.index = (self.index - 1) % len(self.entries)
		self.showImage()

	def next(self):
		if not self.entries:
			return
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
		downloadPage(fit_url(item["url"], item["width"], item["height"], size.width(), size.height()), self.file).addCallback(
			self.gotImage, index).addErrback(lambda failure: None)

	def gotImage(self, failed, index):
		if failed or self.isClosed or index != self.index:
			return
		size = self["image"].instance.size()
		self.load.setPara((size.width(), size.height(), 1, 1, False, 1, "#00000000"))
		self.load.startDecode(self.file)

	def paint(self, pic_info=None):
		ptr = self.load.getData()
		if ptr is not None and self["image"].instance and not self.isClosed:
			self["image"].instance.setPixmap(ptr)


class IMDbVideoGallery(IMDbGrid):
	grid = dict(GALLERY, lines=1)

	def __init__(self, session, title_id, title_name, headers, videos=None):
		IMDbGrid.__init__(self, session, _("Video gallery") + ": " + title_name)
		self.titleId = title_id
		self.titleName = title_name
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
				url = min(urls, key=stream_rank)
				name = get(n, ("name", "value")) or get(n, ("contentType", "displayName", "value")) or _("Video")
				runtime = get(n, ("runtime", "value"), 0) or 0
				videos.append({
					"caption": name, "url": url, "runtime": runtime,
					"thumb": get(n, ("thumbnail", "url")), "width": get(n, ("thumbnail", "width")), "height": get(n, ("thumbnail", "height")),
				})
			return videos or None
		fetch_in_thread(queries, self.headers, accept).addCallback(self.gotVideos)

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
	grid = {"cols": 6, "rows": 2, "x": 80, "y": 140, "w": 290, "h": 385, "gapX": 4, "gapY": 5, "lines": 2}

	def __init__(self, session, title_name, people, headers):
		IMDbGrid.__init__(self, session, _("Cast & crew") + ": " + title_name)
		self.people = people  # [{"id", "caption" (name), "sub" (role), "thumb", "width", "height", "kind": "cast"/"crew"}]
		self.headers = headers
		self.kind = None
		self["key_green"].setText(_("Details"))
		self["key_yellow"].setText(_("Cast") if any(p["kind"] == "cast" for p in people) else "")
		self["key_blue"].setText(_("Crew") if any(p["kind"] == "crew" for p in people) else "")
		self.onLayoutFinish.append(self.start)

	def start(self):
		self.showKind(None)

	def showKind(self, kind):
		self.kind = kind
		self.setItems([p for p in self.people if kind is None or p["kind"] == kind])

	def yellow(self):
		self.showKind(None if self.kind == "cast" else "cast")

	def blue(self):
		self.showKind(None if self.kind == "crew" else "crew")

	def itemName(self, item):
		return item.get("caption") or ""

	def thumbUrl(self, item, width, height):
		# Fill the card, cropping from the top so the face stays in the picture.
		w, h = item.get("width"), item.get("height")
		if w and h and float(w) / h < float(width) / height:
			scaled_h = int(round(float(h) * width / w))
			base = item["thumb"].split("._V1_")[0] if "._V1_" in item["thumb"] else item["thumb"].rsplit(".", 1)[0]
			return "%s._V1_QL75_UX%d_CR0,0,%d,%d_.jpg" % (base, width, width, min(height, scaled_h))
		return imdb_image_url(item["thumb"], width, height, crop=(w, h))

	def openItem(self):
		if self.entries:
			from .extras import IMDbPerson  # Loaded only when a person is opened.
			person = self.entries[self.index]
			self.session.open(IMDbPerson, person["id"], person["caption"], headers=self.headers)
