# -*- coding: UTF-8 -*-
# Extra IMDb screens: person details (bio, known for) and a season/episode browser.
# Every query comes with simpler fallbacks: IMDb's public GraphQL schema is not
# documented, and one unknown field makes the whole query fail.
from json import dumps, loads
from re import sub
from twisted.internet.threads import deferToThread

from enigma import ePicLoad, getDesktop

from Components.ActionMap import HelpableActionMap
from Components.Label import Label
from Components.MenuList import MenuList
from Components.Pixmap import Pixmap
from Components.ScrollLabel import ScrollLabel
from Screens.HelpMenu import HelpableScreen
from Screens.Screen import Screen
from Tools.Directories import SCOPE_PLUGINS, resolveFilename

from . import _
from .ui import arrowActions, downloadPage, get, imdb_translate, listIndex, moveList, safeRemove, text2label, translationLanguage


def scaleSkin(skin):
	# The skins below are drawn for 1280x720: scale coordinates and fonts to the desktop (e.g. 1920x1080).
	try:
		factor = getDesktop(0).size().width() / 1280.0
	except Exception:
		factor = 1.0
	if abs(factor - 1.0) < 0.01:
		return skin

	def scale(match):
		values = []
		for value in match.group(2).split(","):
			value = value.strip()
			values.append(str(int(round(int(value) * factor))) if value.isdigit() else value)
		return '%s="%s"' % (match.group(1), ",".join(values))
	skin = sub(r'(position|size)="([^"]+)"', scale, skin)
	return sub(r'font="(\w+);(\d+)"', lambda m: 'font="%s;%d"' % (m.group(1), int(round(int(m.group(2)) * factor))), skin)


def runQueries(queries, headers, accept):
	# Try each query in turn; return the first parsed answer that accept() likes (or None).
	# Runs inside a worker thread, so blocking requests are fine here.
	from requests import post as requestsPost
	for query in queries:
		try:
			r = requestsPost("https://caching.graphql.imdb.com/", data=dumps({"query": query}), headers=headers, timeout=30.05)
			data = loads(r.content.decode("utf8"))
		except Exception as e:
			print("[IMDb] extras query failed:", str(e))
			continue
		if data.get("errors"):
			print("[IMDb] extras query errors:", str(data["errors"])[:300])
		result = accept(data.get("data") or {})
		if result:
			return result
	return None


def fetchInThread(queries, headers, accept):
	return deferToThread(runQueries, queries, headers, accept)


def formatDate(node):
	# Accept both {displayableProperty: {value: {plainText}}} and {day, month, year}.
	text = get(node, ("displayableProperty", "value", "plainText"))
	if text:
		return text
	parts = [str(get(node, key)) for key in ("day", "month", "year") if get(node, key)]
	return ".".join(parts)


def shorten(text, limit):
	# Fixed labels don't scroll: cut at a word boundary and point to the full-text key.
	text = " ".join((text or "").split())
	if len(text) <= limit:
		return text
	return text[:limit].rsplit(" ", 1)[0] + " \u2026"


PAGE = 8  # Rows per page jump with Left/Right and P+/P-.


class IMDbText(Screen, HelpableScreen):
	skin = """
		<screen name="IMDbText" position="center,center" size="900,560" title="IMDb">
			<widget name="text" position="10,10" size="880,540" font="Regular;20" />
		</screen>"""

	def __init__(self, session, title, text):
		Screen.__init__(self, session)
		HelpableScreen.__init__(self)
		self.skin = scaleSkin(IMDbText.skin)
		self.setTitle(title)
		self["text"] = ScrollLabel(text2label(text))
		self["actionsOk"] = HelpableActionMap(self, "OkCancelActions", {
			"cancel": (self.close, _("Close")),
			"ok": (self.close, _("Close")),
		}, -1)
		self["actionsColor"] = HelpableActionMap(self, "ColorActions", {
			"red": (self.close, _("Close")),
		}, -1)
		self["actionsDir"] = arrowActions(self, {"up": self.pageUp, "down": self.pageDown, "left": self.pageUp, "right": self.pageDown})

	def pageUp(self):
		self["text"].pageUp()

	def pageDown(self):
		self["text"].pageDown()


BUTTONS = """
			<widget name="key_red" position="10,8" size="200,36" font="Regular;20" valign="center" halign="center" backgroundColor="#9f1313" foregroundColor="#ffffff" />
			<widget name="key_green" position="220,8" size="200,36" font="Regular;20" valign="center" halign="center" backgroundColor="#1f771f" foregroundColor="#ffffff" />
			<widget name="key_yellow" position="430,8" size="200,36" font="Regular;20" valign="center" halign="center" backgroundColor="#a08500" foregroundColor="#ffffff" />
			<widget name="key_blue" position="640,8" size="200,36" font="Regular;20" valign="center" halign="center" backgroundColor="#18188b" foregroundColor="#ffffff" />"""


class IMDbPerson(Screen, HelpableScreen):
	skin = """
		<screen name="IMDbPerson" position="center,center" size="900,580" title="IMDb">""" + BUTTONS + """
			<widget name="photo" position="10,55" size="170,250" alphatest="on" />
			<widget name="name" position="195,52" size="695,34" font="Regular;26" />
			<widget name="details" position="195,90" size="695,85" font="Regular;18" foregroundColor="#cccccc" />
			<widget name="bio" position="195,180" size="695,125" font="Regular;18" />
			<widget name="knownlabel" position="10,312" size="880,26" font="Regular;20" foregroundColor="#f0b400" />
			<widget name="list" position="10,342" size="880,200" scrollbarMode="showOnDemand" />
			<widget name="statusbar" position="10,550" size="880,24" font="Regular;17" foregroundColor="#cccccc" />
		</screen>"""

	def __init__(self, session, nameId, nameText="", headers=None):
		Screen.__init__(self, session)
		HelpableScreen.__init__(self)
		self.skin = scaleSkin(IMDbPerson.skin)
		self.nameId = nameId
		self.nameText = nameText
		self.headers = headers or {}
		self.bioText = ""
		self.isClosed = False
		self.photoFile = "/tmp/imdb-person-%s.jpg" % nameId
		self.setTitle(_("IMDb person") + (": " + nameText if nameText else ""))
		self["key_red"] = Label(_("Exit"))
		self["key_green"] = Label("")
		self["key_yellow"] = Label("")
		self["key_blue"] = Label("")
		self["photo"] = Pixmap()
		self["name"] = Label(nameText)
		self["details"] = Label("")
		self["bio"] = Label("")  # Not a ScrollLabel: its native Up/Down handling stole the keys from the list.
		self["knownlabel"] = Label("")
		self.known = []
		self["list"] = MenuList([])
		self["statusbar"] = Label(_("Downloading person details..."))
		self.picload = ePicLoad()
		self.picload.PictureData.get().append(self.paintPhoto)
		self["actionsOk"] = HelpableActionMap(self, "OkCancelActions", {
			"cancel": (self.close, _("Exit")),
			"ok": (self.openTitle, _("Show details of the selected title")),
		}, -1)
		self["actionsColor"] = HelpableActionMap(self, "ColorActions", {
			"red": (self.close, _("Exit")),
			"green": (self.showBio, _("Show the full biography")),
		}, -2)
		# Priority -2: these keys must reach this screen before anything else on the image.
		self["actionsDir"] = arrowActions(self, {"up": self.keyUp, "down": self.keyDown, "left": self.keyLeft, "right": self.keyRight})
		self["actionsChannel"] = HelpableActionMap(self, "ChannelSelectBaseActions", {
			"nextBouquet": (self.keyLeft, _("Page up")),
			"prevBouquet": (self.keyRight, _("Page down")),
		}, -2)
		self.onClose.append(self.cleanup)
		self.onLayoutFinish.append(self.download)

	def cleanup(self):
		self.isClosed = True
		safeRemove(self.photoFile)

	def move(self, step):
		index, how = moveList(self["list"], step, len(self.known))
		# Position on success; on failure the reason, so a user report shows what went wrong.
		if index is None:
			self["statusbar"].setText("%s %+d: %s" % (_("List did not move"), step, how)[:160])
		else:
			self["statusbar"].setText("%d/%d" % (index + 1, len(self.known)))

	def keyUp(self):
		self.move(-1)

	def keyDown(self):
		self.move(1)

	def keyLeft(self):
		self.move(-PAGE)

	def keyRight(self):
		self.move(PAGE)

	def download(self):
		nid = dumps(self.nameId)
		known = """
    knownFor(first: 15) {
      edges {
        node {
          title {
            id
            titleText { text }
            releaseYear { year endYear }
            titleType { text }
            ratingsSummary { aggregateRating }
          }
          %s
        }
      }
    }"""
		queries = [
			"""query { name(id: %s) {
    id
    nameText { text }
    primaryImage { url }
    bio { text { plainText } }
    birthDate { displayableProperty { value { plainText } } }
    birthLocation { text }
    deathDate { displayableProperty { value { plainText } } }
    deathLocation { text }
    primaryProfessions { category { text } }
    %s
  } }""" % (nid, known % "summary { principalCategory { text } principalCharacters { name } }"),
			"""query { name(id: %s) {
    id
    nameText { text }
    primaryImage { url }
    bio { text { plainText } }
    %s
  } }""" % (nid, known % ""),
			"""query { name(id: %s) {
    id
    nameText { text }
    primaryImage { url }
    %s
  } }""" % (nid, known % ""),
		]
		lang = translationLanguage()

		def accept(data):
			person = data.get("name")
			if not person:
				return None
			bio = get(person, ("bio", "text", "plainText"))
			return person, imdb_translate(bio, lang) if (bio and lang) else bio

		fetchInThread(queries, self.headers, accept).addCallback(self.gotPerson)

	def gotPerson(self, result):
		if self.isClosed:
			return
		if not result:
			self["statusbar"].setText(_("IMDb person details unavailable"))
			return
		person, bio = result
		self.nameText = get(person, ("nameText", "text")) or self.nameText
		self["name"].setText(self.nameText)
		self.setTitle(_("IMDb person") + ": " + self.nameText)

		details = []
		professions = ", ".join(get(p, ("category", "text")) for p in get(person, "primaryProfessions", []) or [] if get(p, ("category", "text")))
		if professions:
			details.append(professions)
		born = formatDate(get(person, "birthDate", {}))
		place = get(person, ("birthLocation", "text"))
		if born or place:
			details.append(_("Born") + ": " + ", ".join(x for x in (born, place) if x))
		died = formatDate(get(person, "deathDate", {}))
		place = get(person, ("deathLocation", "text"))
		if died or place:
			details.append(_("Died") + ": " + ", ".join(x for x in (died, place) if x))
		self["details"].setText(text2label("\n".join(details)))

		self.bioText = bio or ""
		self["bio"].setText(text2label(shorten(self.bioText, 330) or _("No biography available.")))
		self["key_green"].setText(_("Biography") if self.bioText else "")

		self.known = []
		for edge in get(person, ("knownFor", "edges"), []) or []:
			node = get(edge, "node", {})
			title = get(node, "title", {})
			tid = get(title, "id")
			if not tid:
				continue
			text = get(title, ("titleText", "text"))
			year = get(title, ("releaseYear", "year"))
			if year:
				endYear = get(title, ("releaseYear", "endYear"))
				text += " (%s%s)" % (year, "-%s" % endYear if endYear else "")
			extras = []
			role = " / ".join(get(c, "name") for c in get(node, ("summary", "principalCharacters"), []) or [] if get(c, "name"))
			if role:
				extras.append(_("as") + " " + role)
			else:
				category = get(node, ("summary", "principalCategory", "text"))
				if category:
					extras.append(category)
			rating = get(title, ("ratingsSummary", "aggregateRating"))
			if rating:
				extras.append("\u2605 %.1f" % rating)
			if extras:
				text += "  \u2014  " + "  ".join(extras)
			self.known.append((text, tid, get(title, ("titleText", "text"))))
		# Two-element rows (text, id), like the plugin's other lists: on some images a row
		# with the text alone counts as a non-selectable separator and the cursor can't move.
		self["list"].setList([(x[0], x[1]) for x in self.known])
		self["knownlabel"].setText(_("Known for") + (" (OK = " + _("details") + ")" if self.known else ": -"))
		self["statusbar"].setText(_("Up/Down: titles - Left/Right: page - OK: details - Green: biography") if self.known else "")

		url = get(person, ("primaryImage", "url"))
		if url:
			url = url.replace("_V1_", "_V1_QL75_UY%d_" % self["photo"].instance.size().height())
			downloadPage(url, self.photoFile).addCallback(self.gotPhoto).addErrback(lambda failure: self.gotPhoto(True))
		else:
			self.gotPhoto(True)

	def gotPhoto(self, failed=None):
		if self.isClosed or not self["photo"].instance:
			return
		filename = resolveFilename(SCOPE_PLUGINS, "Extensions/IMDb/no_poster.png") if failed else self.photoFile
		size = self["photo"].instance.size()
		self.picload.setPara((size.width(), size.height(), 1, 1, False, 1, "#00000000"))
		self.picload.startDecode(filename)

	def paintPhoto(self, picInfo=None):
		ptr = self.picload.getData()
		if ptr is not None and self["photo"].instance:
			self["photo"].instance.setPixmap(ptr)

	def showBio(self):
		if self.bioText:
			self.session.open(IMDbText, self.nameText, self.bioText)

	def openTitle(self):
		index = listIndex(self["list"])
		if self.known and 0 <= index < len(self.known):
			from .ui import IMDB  # Late import: ui imports this module lazily too.
			self.session.open(IMDB, self.known[index][2], imdbId=self.known[index][1])


class IMDbEpisodes(Screen, HelpableScreen):
	skin = """
		<screen name="IMDbEpisodes" position="center,center" size="900,580" title="IMDb">""" + BUTTONS + """
			<widget name="season" position="10,52" size="880,34" font="Regular;24" halign="center" />
			<widget name="list" position="10,92" size="880,320" scrollbarMode="showOnDemand" />
			<widget name="plot" position="10,420" size="880,125" font="Regular;18" />
			<widget name="statusbar" position="10,550" size="880,24" font="Regular;17" foregroundColor="#cccccc" />
		</screen>"""

	def __init__(self, session, titleId, seriesName="", seasonsTotal=0, headers=None):
		Screen.__init__(self, session)
		HelpableScreen.__init__(self)
		self.skin = scaleSkin(IMDbEpisodes.skin)
		self.titleId = titleId
		self.seriesName = seriesName
		self.headers = headers or {}
		self.seasons = [str(n) for n in range(1, (seasonsTotal or 0) + 1)]  # Replaced by IMDb's own list when it arrives.
		self.seasonIndex = 0
		self.episodes = []
		self.plotText = ""
		self.plotFor = None
		self.cache = {}
		self.isClosed = False
		self.request = 0
		self.setTitle(_("Seasons and episodes") + (": " + seriesName if seriesName else ""))
		self["key_red"] = Label(_("Exit"))
		self["key_green"] = Label(_("Previous season"))
		self["key_yellow"] = Label(_("Next season"))
		self["key_blue"] = Label(_("Full plot"))
		self["season"] = Label("")
		self["list"] = MenuList([])
		self["list"].onSelectionChanged.append(self.showPlot)
		self["plot"] = Label("")  # Not a ScrollLabel, for the same reason as the person screen.
		self["statusbar"] = Label(_("Downloading seasons..."))
		self["actionsOk"] = HelpableActionMap(self, "OkCancelActions", {
			"cancel": (self.close, _("Exit")),
			"ok": (self.openEpisode, _("Show details of the selected episode")),
		}, -2)
		self["actionsColor"] = HelpableActionMap(self, "ColorActions", {
			"red": (self.close, _("Exit")),
			"green": (self.prevSeason, _("Previous season")),
			"yellow": (self.nextSeason, _("Next season")),
			"blue": (self.fullPlot, _("Show the full plot of the selected episode")),
		}, -2)
		self["actionsDir"] = arrowActions(self, {"up": self.keyUp, "down": self.keyDown, "left": self.prevSeason, "right": self.nextSeason})
		self["actionsChannel"] = HelpableActionMap(self, "ChannelSelectBaseActions", {
			"nextBouquet": (self.nextSeason, _("Next season")),
			"prevBouquet": (self.prevSeason, _("Previous season")),
		}, -2)
		self.onClose.append(self.markClosed)
		self.onLayoutFinish.append(self.downloadSeasons)

	def markClosed(self):
		self.isClosed = True

	def move(self, step):
		index, how = moveList(self["list"], step, len(self.episodes))
		if index is None:
			self["statusbar"].setText("%s %+d: %s" % (_("List did not move"), step, how)[:160])
		else:
			self["statusbar"].setText("%d/%d" % (index + 1, len(self.episodes)))
		self.showPlot()

	def keyUp(self):
		self.move(-1)

	def keyDown(self):
		self.move(1)

	def downloadSeasons(self):
		query = """query { title(id: %s) {
    episodes {
      displayableSeasons(first: 250) {
        edges { node { text } }
      }
    }
  } }""" % dumps(self.titleId)

		def accept(data):
			edges = get(data, ("title", "episodes", "displayableSeasons", "edges"), []) or []
			return [get(e, ("node", "text")) for e in edges if get(e, ("node", "text"))]

		fetchInThread([query], self.headers, accept).addCallback(self.gotSeasons)

	def gotSeasons(self, seasons):
		if self.isClosed:
			return
		if seasons:
			self.seasons = seasons
		if not self.seasons:
			self["statusbar"].setText(_("No seasons found."))
			return
		self.loadSeason()

	def prevSeason(self):
		if self.seasons and self.seasonIndex > 0:
			self.seasonIndex -= 1
			self.loadSeason()

	def nextSeason(self):
		if self.seasons and self.seasonIndex < len(self.seasons) - 1:
			self.seasonIndex += 1
			self.loadSeason()

	def loadSeason(self):
		season = self.seasons[self.seasonIndex]
		label = season if not season.isdigit() else _("Season %s") % season
		self["season"].setText("\u25c0  %s  (%d/%d)  \u25b6" % (label, self.seasonIndex + 1, len(self.seasons)))
		self["key_green"].setText(_("Previous season") if self.seasonIndex > 0 else "")
		self["key_yellow"].setText(_("Next season") if self.seasonIndex < len(self.seasons) - 1 else "")
		if season in self.cache:
			self.showEpisodes(self.cache[season])
			return
		self["list"].setList([])
		self["plot"].setText("")
		self["statusbar"].setText(_("Downloading episodes..."))
		self.request += 1
		request = self.request
		node = """
          id
          titleText { text }
          series { episodeNumber { episodeNumber seasonNumber } }
          %s"""
		full = node % """releaseDate { day month year }
          ratingsSummary { aggregateRating voteCount }
          runtime { displayableProperty { value { plainText } } }
          plot { plotText { plainText } }"""
		queries = ["""query { title(id: %s) {
    episodes {
      episodes(first: %d, filter: { includeSeasons: [%s] }) {
        edges { node { %s } }
      }
    }
  } }""" % (dumps(self.titleId), first, dumps(season), body) for first, body in ((250, full), (50, full), (50, node % ""))]

		def accept(data):
			edges = get(data, ("title", "episodes", "episodes", "edges"), []) or []
			return [get(e, "node", {}) for e in edges if get(e, ("node", "id"))] or None

		def done(episodes):
			if not self.isClosed and request == self.request:
				self.cache[season] = episodes or []
				self.showEpisodes(self.cache[season])
		fetchInThread(queries, self.headers, accept).addCallback(done)

	def showEpisodes(self, episodes):
		def number(ep):
			n = get(ep, ("series", "episodeNumber", "episodeNumber"))
			return n if isinstance(n, int) else 9999
		self.episodes = sorted(episodes, key=number)
		rows = []
		for ep in self.episodes:
			n = get(ep, ("series", "episodeNumber", "episodeNumber"))
			text = ("E%s - " % n if n else "") + (get(ep, ("titleText", "text")) or "?")
			extras = []
			date = formatDate(get(ep, "releaseDate", {}))
			if date:
				extras.append(date)
			rating = get(ep, ("ratingsSummary", "aggregateRating"))
			if rating:
				extras.append("\u2605 %.1f" % rating)
			runtime = get(ep, ("runtime", "displayableProperty", "value", "plainText"))
			if runtime:
				extras.append(runtime)
			if extras:
				text += "   (" + " | ".join(extras) + ")"
			rows.append((text, get(ep, "id")))  # Two elements: see IMDbPerson.gotPerson.
		self.plotFor = None
		self["list"].setList(rows)
		if rows and self["list"].instance:
			self["list"].instance.moveSelectionTo(0)
		self["statusbar"].setText(_("%d episodes") % len(rows) if rows else _("No episodes found."))
		self.showPlot()

	def currentEpisode(self):
		index = listIndex(self["list"])
		return self.episodes[index] if self.episodes and 0 <= index < len(self.episodes) else None

	def showPlot(self):
		ep = self.currentEpisode()
		epId = get(ep, "id") if ep else None
		if epId and epId == self.plotFor:
			return  # Already shown (the key handler and onSelectionChanged can both call this).
		self.plotFor = epId
		plot = get(ep, ("plot", "plotText", "plainText")) if ep else ""
		self.plotText = plot
		self["plot"].setText(text2label(shorten(plot, 380)))
		lang = translationLanguage()
		if plot and lang:
			def show(translated, epId=get(ep, "id")):
				cur = self.currentEpisode()
				if not self.isClosed and cur and get(cur, "id") == epId:
					self.plotText = translated
					self["plot"].setText(text2label(shorten(translated, 380)))
			deferToThread(imdb_translate, plot, lang).addCallback(show)

	def fullPlot(self):
		ep = self.currentEpisode()
		if ep:
			self.session.open(IMDbText, get(ep, ("titleText", "text")), self.plotText or _("No plot available."))

	def openEpisode(self):
		ep = self.currentEpisode()
		if ep:
			from .ui import IMDB  # Late import: ui imports this module lazily too.
			self.session.open(IMDB, get(ep, ("titleText", "text")), imdbId=get(ep, "id"))
