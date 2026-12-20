# -*- coding: UTF-8 -*-
# Extra IMDb screens: person details (bio, known for) and a season/episode browser.
# Every query comes with simpler fallbacks: IMDb's public GraphQL schema is not
# documented, and one unknown field makes the whole query fail.
from json import dumps, loads
from twisted.internet.threads import deferToThread

from enigma import ePicLoad

from Components.ActionMap import HelpableActionMap
from Components.Label import Label
from Components.MenuList import MenuList
from Components.Pixmap import Pixmap
from Components.ScrollLabel import ScrollLabel
from Screens.HelpMenu import HelpableScreen
from Screens.Screen import Screen
from Tools.Directories import SCOPE_PLUGINS, resolveFilename

from . import _
from .layout import C_ACCENT, C_BG, C_DIM, C_SEL, C_TEXT, screenSkin
from .ui import downloadPage, get, graphQLRequest, imdb_translate, listIndex, moveList, safeRemove, text2label, translationLanguage

# Selection list colours, shared by the person and episode screens.
LIST = 'backgroundColor="%(bg)s" backgroundColorSelected="%(sel)s" foregroundColor="%(text)s" foregroundColorSelected="%(text)s" transparent="1"'


def runQueries(queries, headers, accept):
	# Try each query in turn; return the first parsed answer that accept() likes (or None).
	# Runs inside a worker thread, so blocking requests are fine here.
	for query in queries:
		try:
			r = graphQLRequest(query, headers)  # Same host fallback as the details page.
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
	# An exception in accept() must not leave the screen at "Downloading...": log it and
	# hand None to the callback, like a query that found nothing.
	def failed(failure):
		print("[IMDb] extras query failed:", failure.getErrorMessage())
	return deferToThread(runQueries, queries, headers, accept).addErrback(failed)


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


class IMDbText(Screen, HelpableScreen):


	def __init__(self, session, title, text):
		Screen.__init__(self, session)
		HelpableScreen.__init__(self)
		self.skinName = "IMDbText"
		self.skin = screenSkin("IMDbText", '<widget name="text" position="80,150" size="1760,765" font="Regular;32" foregroundColor="%s" backgroundColor="%s" transparent="1" zPosition="2" />' % (C_TEXT, C_BG), keys=("red",), menu=False)
		self["key_red"] = Label(_("Close"))
		self["statusbar"] = Label("")
		self.setTitle(title)
		self["text"] = ScrollLabel(text2label(text))
		self["actionsOk"] = HelpableActionMap(self, "OkCancelActions", {
			"cancel": (self.close, _("Close")),
			"ok": (self.close, _("Close")),
		}, -1)
		self["actionsColor"] = HelpableActionMap(self, "ColorActions", {
			"red": (self.close, _("Close")),
		}, -1)
		self["actionsDir"] = HelpableActionMap(self, "DirectionActions", {
			"up": (self.pageUp, _("Page up")),
			"down": (self.pageDown, _("Page down")),
			"left": (self.pageUp, _("Page up")),
			"right": (self.pageDown, _("Page down")),
		}, -1)

	def pageUp(self):
		self["text"].pageUp()

	def pageDown(self):
		self["text"].pageDown()


class IMDbPerson(Screen, HelpableScreen):


	def __init__(self, session, nameId, nameText="", headers=None):
		Screen.__init__(self, session)
		HelpableScreen.__init__(self)
		self.skinName = "IMDbPerson"
		self.skin = screenSkin("IMDbPerson", """
	<widget name="photo" position="85,150" size="300,450" alphatest="on" zPosition="2" />
	<widget name="name" position="420,145" size="1420,70" font="Regular;52" valign="center" foregroundColor="%(accent)s" backgroundColor="%(bg)s" transparent="1" zPosition="2" />
	<widget name="details" position="420,222" size="1420,100" font="Regular;30" foregroundColor="%(dim)s" backgroundColor="%(bg)s" transparent="1" zPosition="2" />
	<widget name="bio" position="420,330" size="1420,270" font="Regular;30" foregroundColor="%(text)s" backgroundColor="%(bg)s" transparent="1" zPosition="2" />
	<widget name="knownlabel" position="85,615" size="1760,46" font="Regular;34" valign="center" foregroundColor="%(accent)s" backgroundColor="%(bg)s" transparent="1" zPosition="2" />
	<widget name="list" position="85,665" size="1760,250" font="Regular;30" itemHeight="50" scrollbarMode="showOnDemand" %(list)s zPosition="2" />
""" % {"accent": C_ACCENT, "bg": C_BG, "dim": C_DIM, "text": C_TEXT, "list": LIST % {"bg": C_BG, "sel": C_SEL, "text": C_TEXT}}, menu=False)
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
		self["bio"] = Label("")  # Shortened; GREEN shows the full text.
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
		self["actionsDir"] = HelpableActionMap(self, "DirectionActions", {
			"up": (self.keyUp, _("Previous title")),
			"down": (self.keyDown, _("Next title")),
			"left": (self.keyLeft, _("Previous page")),
			"right": (self.keyRight, _("Next page")),
		}, -2)
		self["actionsChannel"] = HelpableActionMap(self, "ChannelSelectBaseActions", {
			"nextBouquet": (self.keyLeft, _("Page up")),
			"prevBouquet": (self.keyRight, _("Page down")),
		}, -2)
		self.onClose.append(self.cleanup)
		self.onLayoutFinish.append(self.download)

	def cleanup(self):
		self.isClosed = True
		safeRemove(self.photoFile)

	def moveCursor(self, how):
		index = moveList(self["list"], how)
		if self.known:
			self["statusbar"].setText("%d/%d" % (index + 1, len(self.known)))

	def keyUp(self):
		self.moveCursor("moveUp")

	def keyDown(self):
		self.moveCursor("moveDown")

	def keyLeft(self):
		self.moveCursor("pageUp")

	def keyRight(self):
		self.moveCursor("pageDown")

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
		self["bio"].setText(text2label(shorten(self.bioText, 560) or _("No biography available.")))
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
		# Two-element rows (text, id): eListboxPythonStringContent treats a one-element
		# tuple as a non-selectable row, and the cursor would not move onto it.
		self["list"].setList([(x[0], x[1]) for x in self.known])
		self["knownlabel"].setText(_("Known for") + (" (OK = " + _("details") + ")" if self.known else ": -"))
		self["statusbar"].setText("1/%d" % len(self.known) if self.known else "")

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


	def __init__(self, session, titleId, seriesName="", seasonsTotal=0, headers=None):
		Screen.__init__(self, session)
		HelpableScreen.__init__(self)
		self.skinName = "IMDbEpisodes"
		self.skin = screenSkin("IMDbEpisodes", """
	<widget name="season" position="80,140" size="1760,64" font="Regular;42" halign="center" valign="center" foregroundColor="%(accent)s" backgroundColor="%(bg)s" transparent="1" zPosition="2" />
	<widget name="list" position="80,212" size="1760,480" font="Regular;32" itemHeight="60" scrollbarMode="showOnDemand" %(list)s zPosition="2" />
	<widget name="plot" position="80,705" size="1760,210" font="Regular;30" foregroundColor="%(text)s" backgroundColor="%(bg)s" transparent="1" zPosition="2" />
""" % {"accent": C_ACCENT, "bg": C_BG, "text": C_TEXT, "list": LIST % {"bg": C_BG, "sel": C_SEL, "text": C_TEXT}}, menu=False)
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
		self["plot"] = Label("")  # Shortened; BLUE shows the full plot.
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
		self["actionsDir"] = HelpableActionMap(self, "DirectionActions", {
			"up": (self.keyUp, _("Previous episode")),
			"down": (self.keyDown, _("Next episode")),
			"left": (self.prevSeason, _("Previous season")),
			"right": (self.nextSeason, _("Next season")),
		}, -2)
		self["actionsChannel"] = HelpableActionMap(self, "ChannelSelectBaseActions", {
			"nextBouquet": (self.nextSeason, _("Next season")),
			"prevBouquet": (self.prevSeason, _("Previous season")),
		}, -2)
		self.onClose.append(self.markClosed)
		self.onLayoutFinish.append(self.downloadSeasons)

	def markClosed(self):
		self.isClosed = True

	def moveCursor(self, how):
		index = moveList(self["list"], how)
		if self.episodes:
			self["statusbar"].setText("%d/%d" % (index + 1, len(self.episodes)))
		self.showPlot()

	def keyUp(self):
		self.moveCursor("moveUp")

	def keyDown(self):
		self.moveCursor("moveDown")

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
		self["plot"].setText(text2label(shorten(plot, 600)))
		lang = translationLanguage()
		if plot and lang:
			def show(translated, epId=get(ep, "id")):
				cur = self.currentEpisode()
				if not self.isClosed and cur and get(cur, "id") == epId:
					self.plotText = translated
					self["plot"].setText(text2label(shorten(translated, 600)))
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


def charts():
	# IMDb charts (chartTitles): (chart type, menu label). Tested live; IMDb localises the titles.
	# A function, so the labels follow a language change without a restart.
	return (
		("TOP_RATED_MOVIES", _("Top 250 movies")),
		("TOP_RATED_TV_SHOWS", _("Top 250 TV shows")),
		("MOST_POPULAR_MOVIES", _("Most popular movies")),
		("MOST_POPULAR_TV_SHOWS", _("Most popular TV shows")),
		("LOWEST_RATED_MOVIES", _("Lowest rated movies")),
	)


class IMDbChart(Screen, HelpableScreen):

	def __init__(self, session, chartType, chartName, headers=None):
		Screen.__init__(self, session)
		HelpableScreen.__init__(self)
		self.skinName = "IMDbChart"
		self.skin = screenSkin("IMDbChart", """
	<widget name="list" position="80,150" size="1760,765" font="Regular;32" itemHeight="51" scrollbarMode="showOnDemand" %(list)s zPosition="2" />
""" % {"list": LIST % {"bg": C_BG, "sel": C_SEL, "text": C_TEXT}}, keys=("red",), menu=False)
		self.chartType = chartType
		self.headers = headers or {}
		self.titles = []
		self.isClosed = False
		self.setTitle(_("IMDb charts") + ": " + chartName)
		self["key_red"] = Label(_("Exit"))
		self["list"] = MenuList([])
		self["statusbar"] = Label(_("Query IMDb: %s") % chartName)
		self["actionsOk"] = HelpableActionMap(self, "OkCancelActions", {
			"cancel": (self.close, _("Exit")),
			"ok": (self.openTitle, _("Show details of the selected title")),
		}, -2)
		self["actionsColor"] = HelpableActionMap(self, "ColorActions", {
			"red": (self.close, _("Exit")),
		}, -2)
		self["actionsDir"] = HelpableActionMap(self, "DirectionActions", {
			"up": (lambda: self.moveCursor("moveUp"), _("Previous title")),
			"down": (lambda: self.moveCursor("moveDown"), _("Next title")),
			"left": (lambda: self.moveCursor("pageUp"), _("Previous page")),
			"right": (lambda: self.moveCursor("pageDown"), _("Next page")),
		}, -2)
		self["actionsChannel"] = HelpableActionMap(self, "ChannelSelectBaseActions", {
			"nextBouquet": (lambda: self.moveCursor("pageUp"), _("Previous page")),
			"prevBouquet": (lambda: self.moveCursor("pageDown"), _("Next page")),
		}, -2)
		self.onClose.append(self.markClosed)
		self.onLayoutFinish.append(self.download)

	def markClosed(self):
		self.isClosed = True

	def moveCursor(self, how):
		index = moveList(self["list"], how)
		if self.titles:
			self["statusbar"].setText("%d/%d" % (index + 1, len(self.titles)))

	def download(self):
		node = """id
          titleText { text }
          titleType { text }
          releaseYear { year endYear }
          %s"""
		queries = ["""query { chartTitles(first: 250, chart: { chartType: %s }) {
    edges { currentRank node { %s } }
  } }""" % (self.chartType, node % extra) for extra in ("ratingsSummary { aggregateRating voteCount }", "")]

		def accept(data):
			edges = get(data, ("chartTitles", "edges"), []) or []
			return [edge for edge in edges if get(edge, ("node", "id"))] or None

		fetchInThread(queries, self.headers, accept).addCallback(self.gotChart)

	def gotChart(self, edges):
		if self.isClosed:
			return
		self.titles = []
		rows = []
		for i, edge in enumerate(edges or []):
			node = get(edge, "node", {})
			rank = get(edge, "currentRank") or i + 1
			text = "%d.  %s" % (rank, get(node, ("titleText", "text")) or "?")
			extras = []
			year = get(node, ("releaseYear", "year"))
			if year:
				endYear = get(node, ("releaseYear", "endYear"))
				extras.append("%s%s" % (year, "-%s" % endYear if endYear and endYear != year else ""))
			typ = get(node, ("titleType", "text"))
			if typ and typ != "Movie":
				extras.append(typ)
			if extras:
				text += " (%s)" % ", ".join(extras)
			rating = get(node, ("ratingsSummary", "aggregateRating"))
			if rating:
				text += "   \u2605 %.1f" % rating
			self.titles.append((get(node, "id"), get(node, ("titleText", "text"))))
			rows.append((text, get(node, "id")))  # Two elements: see IMDbPerson.gotPerson.
		self["list"].setList(rows)
		self["statusbar"].setText("1/%d" % len(rows) if rows else _("IMDb Download failed"))

	def openTitle(self):
		index = listIndex(self["list"])
		if self.titles and 0 <= index < len(self.titles):
			from .ui import IMDB  # Late import: ui imports this module lazily too.
			titleId, name = self.titles[index]
			self.session.open(IMDB, name or titleId, imdbId=titleId)
