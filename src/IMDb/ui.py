# -*- coding: UTF-8 -*-
from json import dumps, loads
from os import makedirs, remove
from os.path import isdir, isfile, split, splitext
from re import escape, finditer, match, sub
from shutil import copy
from threading import Lock
from time import strftime, strptime
from urllib.parse import quote_plus
from twisted.internet.threads import deferToThread

from enigma import ePicLoad, eServiceCenter, eServiceReference, eTimer

from Components.ActionMap import HelpableActionMap
from Components.Button import Button
from Components.Label import Label
from Components.Language import language
from Components.MenuList import MenuList
from Components.MovieList import KNOWN_EXTENSIONS
from Components.Pixmap import Pixmap
from Components.PluginComponent import plugins
from Components.ProgressBar import ProgressBar
from Components.ScrollLabel import ScrollLabel
from Components.Slider import Slider
from Components.Sources.Boolean import Boolean
from Components.Sources.StaticText import StaticText
from Screens.ChoiceBox import ChoiceBox
from Screens.HelpMenu import HelpableScreen
from Screens.InfoBar import MoviePlayer
from Screens.Screen import Screen
from Screens.Setup import Setup
from Screens.VirtualKeyBoard import VirtualKeyBoard
from Tools.Directories import SCOPE_PLUGINS, fileExists, isPluginInstalled, resolveFilename

from . import _, ngettext, __version__
from .layout import nativeRing, stars, yearRange
from .plugin import config


class IMDbNetwork:
	@staticmethod
	def fetch(url, params, data, headers):
		# Load HTTP support only for an actual request, outside the GUI thread.
		from requests import get as requestsGet, post as requestsPost
		return (requestsPost if data else requestsGet)(url, params=params, data=data, headers=headers, timeout=30.05)


def getPage(url, params=None, data=None, headers=None):
	return deferToThread(IMDbNetwork.fetch, url, params, data, headers)


def savePage(response, filename):
	response.raise_for_status()
	try:
		with open(filename, "wb") as f:
			f.write(response.content)
	except Exception as e:
		return e


def fetchToFile(url, filename, params, headers):
	return savePage(IMDbNetwork.fetch(url, params, None, headers), filename)


def downloadPage(url, filename, params=None, headers=None):
	# Download and write the file in a worker thread (backdrops are a few 100 KB: no disk I/O in the
	# GUI thread). The result is None, or the exception when writing failed; HTTP errors fail.
	return deferToThread(fetchToFile, url, filename, params, headers)


def writeText(filename, text):
	dirname = split(filename)[0]
	if dirname and not isdir(dirname):
		makedirs(dirname)
	with open(filename, "w", encoding="utf-8") as f:
		f.write(text)


# IMDb answers the same GraphQL queries on all three hosts. The caching host is tried
# first; when a host fails (no connection, timeout, HTTP 403/429/5xx, bot check), the
# request is repeated on the next one, and the host that answered is tried first next time.
GRAPHQL_HOSTS = ["https://caching.graphql.imdb.com/", "https://api.graphql.imdb.com/", "https://graphql.imdb.com/"]
GRAPHQL_LOCK = Lock()


class IMDbBlocked(Exception):
	# HTTP 202 with "x-amzn-waf-action": IMDb's bot check (AWS WAF) refused the request.
	pass


def graphQLRequest(query, headers=None):
	# Blocking: runs in a worker thread. Returns the requests response of the first host
	# that answered; GraphQL errors in the body are left to the caller.
	from requests import RequestException, post as requestsPost
	data = dumps({"query": query})
	with GRAPHQL_LOCK:
		hosts = list(GRAPHQL_HOSTS)
	error = None
	for host in hosts:
		try:
			response = requestsPost(host, data=data, headers=headers or {}, timeout=20)
		except RequestException as e:
			error = e
			continue
		if response.status_code == 202 and response.headers.get("x-amzn-waf-action"):
			error = IMDbBlocked(host)
			continue
		if response.status_code in (403, 429) or response.status_code >= 500:
			error = RequestException("HTTP %d" % response.status_code)
			continue
		with GRAPHQL_LOCK:  # Worker threads share the list: the host that answered goes first.
			if host in GRAPHQL_HOSTS and host != GRAPHQL_HOSTS[0]:
				GRAPHQL_HOSTS.remove(host)
				GRAPHQL_HOSTS.insert(0, host)
		return response
	raise error


def graphQLError(response):
	# The first GraphQL error message of a response, or "" (also for unparsable bodies).
	try:
		errors = loads(response.content.decode("utf8")).get("errors")
	except Exception:
		return ""
	return (get(errors, "message") or "") if errors else ""


def suggestionSearch(term):
	# Blocking: runs in a worker thread. IMDb's quick search, as GraphQL-like search edges.
	# Only English titles and no plots, so it is used only when mainSearch fails.
	from requests import get as requestsGet
	from urllib.parse import quote
	skip = ("tvEpisode", "videoGame", "podcastSeries", "podcastEpisode")
	r = requestsGet("https://v3.sg.media-imdb.com/suggestion/x/%s.json" % quote(term.lower()), headers={"User-Agent": "Mozilla/5.0"}, timeout=20)
	r.raise_for_status()
	edges = []
	for item in r.json().get("d", []):
		if not str(item.get("id", "")).startswith("tt") or item.get("qid") in skip:
			continue
		years = str(item.get("yr", "")).split("-")
		image = item.get("i") or {}
		edges.append({"node": {"entity": {
			"id": item["id"],
			"titleText": {"text": item.get("l", "")},
			"titleType": {"id": item.get("qid", ""), "text": item.get("q", "")},
			"releaseYear": {"year": item.get("y"), "endYear": int(years[1]) if len(years) > 1 and years[1].isdigit() else None},
			"primaryImage": {"url": image.get("imageUrl"), "width": image.get("width"), "height": image.get("height")} if image.get("imageUrl") else None,
		}}})
	return edges


def postGraphQL(query, headers=None):
	# The query carries its values inline (no GraphQL variables); the request runs in a worker thread.
	return deferToThread(graphQLRequest, query, headers)


def bestPlaybackUrl(video):
	# The video's stream: HLS before MP4 before the rest (WebM at the time of writing).
	urls = [get(v, "url") for v in get(video, "playbackURLs", []) if get(v, "url")]

	def rank(url):
		if ".m3u8" in url:
			return 1
		if ".mp4" in url:
			return 2
		return 3
	return min(urls, key=rank) if urls else None


def safeRemove(*names):
	for name in names:
		try:
			remove(name)
		except OSError:
			pass


def quoteEventName(eventName):
	# BBC uses '\x86' markers in program names, remove them
	if isinstance(eventName, bytes):
		eventName = eventName.decode("utf8", "ignore")
	return quote_plus(eventName.replace("\x86", "").replace("\x87", ""))


def listIndex(menu):
	# Selected row of a MenuList; the content method exists on every image.
	return menu.l.getCurrentSelectionIndex()


def moveList(menu, how):
	# how: "moveUp", "moveDown", "pageUp" or "pageDown" (eListbox constants on every image).
	if menu.instance:
		menu.instance.moveSelection(getattr(menu.instance, how))
	return listIndex(menu)


def filmPath(ref):
	# Path of a local recording or film without its extension, None for everything else (folder, stream).
	path = ref.getPath() if ref else ""
	return splitext(path)[0] if path and isfile(path) else None


def titleFromFile(ref):
	# Title from the file name of a local recording or film ("The.Matrix.1999.1080p.mkv" -> "The Matrix 1999").
	# Streams and live channels give nothing (a service reference may keep the URL encoded: "http%3a//").
	try:
		path = ref and ref.getPath()
	except Exception:
		path = None
	if not path or "://" in path or "%3a//" in path.lower():
		return ""
	root = splitext(path.rstrip("/").split("/")[-1])[0]
	# enigma2 recordings: "YYYYMMDD HHMM - Channel - Title", split recordings end in "_001".
	recording = match(r"\d{8} \d{4} - .+? - (.+?)(?:_\d{3})?$", root)
	if recording:
		root = recording.group(1)
	name = sub(r"[\W_]+", " ", root).strip()
	# Release names: keep the title and the year after it, drop the tags ("1917 2019 1080p" -> "1917 2019").
	year = next((y for y in finditer(r"\b(?:19|20)\d{2}\b", name) if y.start() > 0), None)
	if year:
		name = name[:year.end()]
	return cleanEventName(name)


def cleanEventName(eventName):
	if not isinstance(eventName, str):
		return eventName
	eventName = eventName.replace("\x86", "").replace("\x87", "")
	# Ignore tags: trimmed and case-insensitive ("HD, Prima TV" used to keep the leading space of " Prima TV").
	for tag in config.plugins.imdb.ignore_tags.value.split(","):
		tag = tag.strip()
		if tag:
			eventName = sub(r"(?i)" + escape(tag), " ", eventName)
	return " ".join(eventName.split())


# Prevent labels from processing escape characters.
def text2label(text):
	return sub(r'\\([cnrt])', r'\\\r\1', text)


# Return the JSON element described by path (str/tuple/list), or default
# if it doesn't exist.  If an item in path is a list use the first
# element.	E.g.
#	get(json, ('key1', 'array', 'key2'))
# is equivalent to
#	json['key1']['array'][0]['key2']
# whilst also testing each key exists.
def get(json, path, default=""):
	if not isinstance(path, (list, tuple)):
		path = (path,)
	for key in path:
		if not json:
			return default
		if isinstance(json, list):
			json = json[0]
		if key not in json:
			return default
		json = json[key]
	if json is None:  # JSON null: IMDb sends it for many missing fields.
		return default
	if isinstance(json, str):
		# It's possible UTF-8 has itself been converted to UTF-8
		# (e.g. the storyline of "As You Want Me" / "Come mi vuoi",
		# although it seems that one's been fixed)...
		try:
			json = json.encode("latin1").decode("utf8")
		except Exception:
			pass
		# ...or CP1252 (a review of Blunt Talk by drinkdrunkthedifferencei).
		try:
			json = json.encode("latin1").decode("cp1252")
		except Exception:
			pass
	return json


TRANSLATE_CHUNK = 4000  # Characters per request; longer texts are split on paragraph/sentence boundaries.
_translateCache = {}


def _splitForTranslation(text, limit=TRANSLATE_CHUNK):
	# [(chunk, separator)]: the separator (line break or space) is put back after the translation,
	# Google trims the chunks.
	chunks = []
	while len(text) > limit:
		newline = text.rfind("\n", 0, limit)
		sentence = text.rfind(". ", 0, limit)
		if newline > 0 and newline >= sentence:
			chunks.append((text[:newline], "\n"))
			text = text[newline + 1:]
		elif sentence > 0:
			chunks.append((text[:sentence + 1], " "))
			text = text[sentence + 2:]
		else:
			chunks.append((text[:limit], ""))
			text = text[limit:]
	if text:
		chunks.append((text, ""))
	return chunks


def imdb_translate(text, lang):
	# Google Translate (gtx client, no API key). Blocking: call it from a worker thread (deferToThread).
	# Returns the original text when translating fails.
	if not text or not lang or lang == "en":
		return text
	key = (lang, text)
	if key in _translateCache:
		return _translateCache[key]
	try:
		from requests import post as requestsPost  # Needed only when translating.
		out = []
		for chunk, separator in _splitForTranslation(text):
			# POST keeps long synopses and reviews out of the URL (GET failed with "URI too long").
			r = requestsPost(
				"https://translate.googleapis.com/translate_a/single",
				params={"client": "gtx", "sl": "auto", "tl": lang, "dt": "t"},
				data={"q": chunk},
				timeout=10
			)
			r.raise_for_status()
			# Google returns nested lists, extract the translated text
			out.append("".join(part[0] for part in r.json()[0] if part and part[0]) + separator)
		translated = "".join(out).strip() or text
	except Exception as e:
		print("[IMDb] translation failed:", str(e))
		return text
	if len(_translateCache) > 500:
		_translateCache.clear()
	_translateCache[key] = translated
	return translated


def translationLanguage():
	# Return the UI language to translate into, or None when translation is off or not needed.
	if not config.plugins.imdb.translate_texts.value:
		return None
	lang = language.getLanguage().split("_")[0]
	return lang if lang and lang != "en" else None


SCROLL_LABELS = ("detailslabel", "castlabel", "extralabel")


def personCard(credit, role, kind):
	# One card of the cast & crew screen, from a principalCreditsV2 credit.
	return {
		"id": get(credit, ("name", "id")),
		"caption": get(credit, ("name", "nameText", "text")),
		"sub": role,
		"thumb": get(credit, ("name", "primaryImage", "url")) or None,
		"width": get(credit, ("name", "primaryImage", "width")),
		"height": get(credit, ("name", "primaryImage", "height")),
		"kind": kind,
	}


def refreshScrollLabel(label):
	# Set the same text again so the ScrollLabel recomputes its pages for its now-visible area.
	text = label.getText()
	if text:
		label.setText(text)


def fullScreenSkin():
	# The plugin's own full-screen layout (see layout.py): 1920-based, scaled to HD/FHD/WQHD/UHD.
	from .layout import C_ACCENT, C_BG, C_DIM, C_LINK, C_SEL, C_TEXT, nativeRing, screenSkin
	# The ring is drawn by eSlider; the arc colour follows the rating (fillFullScreen). Images without
	# orCircular show the rating number only.
	ring = '<widget name="ring" position="565,298" size="80,80" orientation="orCircular" foregroundColor="%s" borderColor="#00303030" ringWidth="6" transparent="1" zPosition="2" />' % C_ACCENT if nativeRing() else ""
	return screenSkin("IMDbFullScreen", """
	<widget name="backdrop" position="0,120" size="1920,810" zPosition="-1" alphatest="on" />
	<widget name="poster" position="85,165" size="430,645" zPosition="2" alphatest="on" />
	<widget source="title" render="Label" position="560,160" size="1280,72" font="Regular;54" valign="center" foregroundColor="%(accent)s" backgroundColor="%(bg)s" transparent="1" zPosition="2" />
	<widget name="infoline" position="560,236" size="1280,46" font="Regular;30" valign="center" foregroundColor="%(dim)s" backgroundColor="%(bg)s" transparent="1" zPosition="2" />
	%(ring)s
	<widget name="ringtext" position="565,298" size="80,80" font="Regular;24" halign="center" valign="center" foregroundColor="%(text)s" backgroundColor="%(bg)s" transparent="1" zPosition="3" />
	<widget name="ratinglabel" position="670,298" size="1170,42" font="Regular;31" valign="center" foregroundColor="%(text)s" backgroundColor="%(bg)s" transparent="1" zPosition="2" />
	<widget name="tagline" position="670,340" size="1170,40" font="Regular;29" valign="center" foregroundColor="%(link)s" backgroundColor="%(bg)s" transparent="1" zPosition="2" />
	<widget name="plotlabel" position="560,398" size="1280,212" font="Regular;31" foregroundColor="%(text)s" backgroundColor="%(bg)s" transparent="1" zPosition="2" />
	<widget name="detailslabel" position="560,620" size="600,295" font="Regular;29" foregroundColor="%(text)s" backgroundColor="%(bg)s" transparent="1" zPosition="2" />
	<widget name="castbar" position="1185,624" size="5,285" backgroundColor="%(link)s" zPosition="2" />
	<widget name="castlabel" position="1205,620" size="640,295" font="Regular;29" foregroundColor="%(text)s" backgroundColor="%(bg)s" transparent="1" zPosition="2" />
	<widget name="extralabel" position="85,245" size="1750,670" font="Regular;30" foregroundColor="%(text)s" backgroundColor="%(bg)s" transparent="1" zPosition="2" />
	<widget name="resultsheader" position="110,140" size="1700,70" font="Regular;46" halign="center" valign="center" foregroundColor="%(accent)s" backgroundColor="%(bg)s" transparent="1" zPosition="2" />
	<widget name="menu" position="110,225" size="1700,690" itemHeight="230" scrollbarMode="showOnDemand" backgroundColor="%(bg)s" backgroundColorSelected="%(sel)s" foregroundColor="%(text)s" foregroundColorSelected="%(text)s" transparent="1" zPosition="2" />
""" % {"accent": C_ACCENT, "bg": C_BG, "dim": C_DIM, "link": C_LINK, "sel": C_SEL, "text": C_TEXT, "ring": ring})


STARS_WIDTHS = (210, 315, 420, 630)  # starsbar_*.png: 210 px (HD) and the larger ones per resolution.


def starsWidth(width):
	return min(STARS_WIDTHS, key=lambda w: abs(w - width))


def starsFile(kind, width):
	# kind: "empty" or "filled", width: one of STARS_WIDTHS.
	from .layout import pluginFile
	return pluginFile("starsbar_%s%s.png" % (kind, "" if width == STARS_WIDTHS[0] else "_%d" % width))


def defaultSkin():
	# The plugin's own IMDB screen, used when the image skin has none: 1920-based, scaled to the desktop.
	from .layout import s, scaleSkin
	skin = scaleSkin("""
		<screen name="IMDB" position="center,center" size="1260,780">
			<widget name="key_red" position="0,0" size="270,60" font="Regular;27" valign="center" halign="center" backgroundColor="#9f1313" foregroundColor="#ffffff" />
			<widget name="key_green" position="285,0" size="270,60" font="Regular;27" valign="center" halign="center" backgroundColor="#1f771f" foregroundColor="#ffffff" />
			<widget name="key_yellow" position="570,0" size="270,60" font="Regular;27" valign="center" halign="center" backgroundColor="#a08500" foregroundColor="#ffffff" />
			<widget name="key_blue" position="855,0" size="270,60" font="Regular;27" valign="center" halign="center" backgroundColor="#18188b" foregroundColor="#ffffff" />
			<eLabel position="1155,0" size="105,60" text="MENU" font="Regular;24" valign="center" halign="center" backgroundColor="#404040" foregroundColor="#ffffff" />
			<widget source="title" render="Label" position="15,68" size="840,68" valign="center" font="Regular;33" />
			<widget name="ratinglabel" position="885,105" size="315,33" halign="center" font="Regular;27" foregroundColor="#f0b400" />
			<widget name="poster" position="6,143" size="144,210" alphatest="on" />
			<widget name="detailslabel" position="165,143" size="1080,245" font="Regular;27" />
			<widget name="castlabel" position="15,398" size="1230,330" font="Regular;27" />
			<widget name="extralabel" position="15,68" size="1230,660" font="Regular;27" />
			<widget name="menu" position="15,180" size="1230,540" font="Regular;30" itemHeight="45" zPosition="3" scrollbarMode="showOnDemand" />
			<widget name="statusbar" position="15,740" size="1230,32" font="Regular;24" foregroundColor="#cccccc" />
		</screen>""")
	# The stars bar can't be scaled on every image (an eSlider draws its pixmap as it is): use the
	# picture made for this resolution, at its own size.
	width = starsWidth(s(315))
	stars = """
			<widget name="starsbg" pixmap="%s" position="%d,%d" size="%d,%d" zPosition="0" transparent="1" alphatest="on" />
			<widget name="stars" pixmap="%s" position="%d,%d" size="%d,%d" zPosition="1" transparent="1" />
		</screen>""" % (starsFile("empty", width), s(885), s(70), width, round(width / 10), starsFile("filled", width), s(885), s(70), width, round(width / 10))
	return skin.replace("\n\t\t</screen>", stars)


class IMDB(Screen, HelpableScreen):
	openScreens = 0
	# enigma2 clears the instance dict when a screen closes: late callbacks then see this class value.
	isClosed = True

	def __init__(self, session, eventName, callbackNeeded=False, save=False, savepath=None, localpath=None, imdbId=None):
		Screen.__init__(self, session)
		HelpableScreen.__init__(self)
		# Own full-screen layout unless the user prefers the image skin's IMDB screen.
		self.rich = config.plugins.imdb.fullscreen.value
		if self.rich:
			self.skinName = "IMDbFullScreen"
			self.skin = fullScreenSkin()
		else:
			self.skin = defaultSkin()  # Only used when the image skin has no IMDB screen.
			# Set here, not as skin attribute: enigma2 translates skin titles with its own catalogue only.
			self.setTitle(_("The Internet Movie Database"))

		eventName = cleanEventName(eventName)

		self.eventName = eventName

		self.callbackNeeded = callbackNeeded
		self.callbackData = ""
		self.callbackGenre = ""

		# Saving is always enabled (save is ignored). savepath is the path of the film without its extension:
		# the text and the poster are then saved next to it. Without it, everything goes to the log folder.
		self.filmPath = savepath
		self.localpath = localpath

		self.imdbId = imdbId
		self.titleId = None
		self.pendingTitleId = None
		self.originalName = ""
		self.reviewsJSON = None
		self.reviewsPending = None  # Title id whose reviews are being downloaded.
		self.people = []
		self.peopleCards = []
		self.seriesInfo = None
		self.seasonsTotal = 0
		self.isClosed = False
		self.plotTimer = eTimer()
		self.plotTimer.callback.append(self.translatePlot)
		self.onClose.append(self.markClosed)
		# The first IMDb screen keeps the usual /tmp/poster.jpg; screens opened on top of it
		# (from a person or an episode) get their own files so they don't overwrite it.
		self.depth = depth = IMDB.openScreens
		IMDB.openScreens += 1
		self.posterFile = "/tmp/poster.jpg" if depth == 0 else "/tmp/poster-%d.jpg" % depth
		self.posterBigFile = "/tmp/poster-big.jpg" if depth == 0 else "/tmp/poster-big-%d.jpg" % depth

		self["poster"] = Pixmap()
		self.picload = ePicLoad()
		self.picload.PictureData.get().append(self.paintPosterPixmapCB)
		self.poster_pos = None

		self["stars"] = ProgressBar()
		self["starsbg"] = Pixmap()
		self["stars"].hide()
		self["starsbg"].hide()
		self.ratingstars = -1

		self["title"] = StaticText(_("The Internet Movie Database"))
		# map new source -> old component

		def setText(txt):
			StaticText.setText(self["title"], txt)
			self["titellabel"].setText(txt)
		self["title"].setText = setText
		self["titellabel"] = Label()
		self["detailslabel"] = ScrollLabel("")
		self["castlabel"] = ScrollLabel("")
		self["extralabel"] = ScrollLabel("")
		self["statusbar"] = Label("")
		self["ratinglabel"] = Label("")
		# Widgets of the full-screen layout (ignored by skins that don't place them).
		self["backdrop"] = Pixmap()
		self["infoline"] = Label("")
		# Rating ring: a circular Slider where eSlider supports it (also usable by image skins:
		# <widget name="ring" orientation="orCircular" ... />); without it only ringtext shows the rating.
		self.nativeRing = nativeRing()
		self["ring"] = Slider(0, 100)
		self["ringtext"] = Label("")
		self["ring"].hide()
		self["ringtext"].hide()
		self["tagline"] = Label("")
		self["plotlabel"] = Label("")
		self["resultsheader"] = Label(_("Please select the matching entry"))
		self["castbar"] = Label("")
		self.hasRating = False
		self.backdropFile = None
		self.backdropLoad = ePicLoad()
		self.backdropLoad.PictureData.get().append(self.paintBackdrop)
		self.images = None  # Title images for the backdrop and the gallery (fetched once per title).
		self.imagesFor = None
		self.resultMeta = {}
		self.thumbs = {}
		self.thumbQueue = []
		self.resultlist = []
		if self.rich:
			from enigma import eListboxPythonMultiContent, gFont
			from .layout import s as scaled
			self["menu"] = MenuList([], content=eListboxPythonMultiContent)
			self["menu"].l.setFont(0, gFont("Regular", scaled(36)))
			self["menu"].l.setFont(1, gFont("Regular", scaled(28)))
			self["menu"].l.setFont(2, gFont("Regular", scaled(27)))
			self["menu"].l.setItemHeight(scaled(230))
		else:
			self["menu"] = MenuList(self.resultlist)
		self["menu"].hide()
		self["menu"].onSelectionChanged.append(self.searchPlot)
		self["key_red"] = Button(_("Exit"))
		self["key_green"] = Button("")
		self["key_yellow"] = Button("")
		self["key_blue"] = Button("")
		self["key_help"] = Boolean(True)  # for auto buttons
		self["key_menu"] = Boolean(True)  # for auto buttons
		self["VKeyIcon"] = Boolean(False)  # for auto buttons

		# 0 = multiple query selection menu page
		# 1 = movie info page
		# 2 = extra infos page
		# 3 = synopsis page
		# 4 = reviews page
		self.Page = 0

		self.lang = "en-US" if config.plugins.imdb.force_english.value else language.getLanguage().replace("_", "-")
		try:
			self.country = self.lang.split("-")[1]
		except Exception:
			self.country = None

		self["actionsOk"] = HelpableActionMap(self, "OkCancelActions",
		{
			"ok": (self.okPressed, _("Show details; on the details page, play the trailer")),
			"cancel": (self.exit, _("Exit IMDb search")),
		}, -1)
		self["actionsColor"] = HelpableActionMap(self, "ColorActions",
		{
			"red": (self.exit, _("Exit IMDb search")),
			"green": (self.showMenu, _("Show list of matched movies and series")),
			"yellow": (self.yellowPressed, _("Show details, or the cast & crew list when the details are shown")),
			"blue": (self.showExtras, _("Show movie and series extra details")),
		}, -1)
		self["actionsMovieSel"] = HelpableActionMap(self, ["MenuActions", "InfoActions"],
		{
			"menu": (self.contextMenuPressed, _("Menu")),
		}, -1)
		self["actionsIMDb"] = HelpableActionMap(self, "IMDbActions",
		{
			"poster": (self.bigPoster, _("Show a bigger poster")),
			"reviews": (self.showReviews, _("Show first page of user reviews")),
			"synopsis": (self.showSynopsis, _("Show movie and series synopsis")),
		}, -1)
		self["actionsDir"] = HelpableActionMap(self, "DirectionActions",
		{
			"down": (self.pageDown, _("Page down")),
			"up": (self.pageUp, _("Page up")),
		}, -1)

		self.onLayoutFinish.append(self.fitStars)
		self.onLayoutFinish.append(self.updateRichLayout)  # First layout pass, now that the widgets exist.
		self.onLayoutFinish.append(self.getIMDB)

	def fitStars(self):
		# Many FHD skins reserve 315 px for the stars, but show the 210 px picture there. It is not scaled, so all
		# ten stars were filled from a rating of 6.7 on. Use the picture that was made for the width in the skin.
		from .layout import loadPixmap
		for name, kind in (("starsbg", "empty"), ("stars", "filled")):
			widget = self[name]
			picture = str(dict(widget.skinAttributes or ()).get("pixmap", ""))
			if not widget.instance or not picture.endswith("/IMDb/starsbar_%s.png" % kind):
				continue  # Not in the skin, or a picture of its own.
			width = starsWidth(widget.instance.size().width())
			pixmap = loadPixmap(starsFile(kind, width)) if width != STARS_WIDTHS[0] else None
			if pixmap:
				widget.instance.setPixmap(pixmap)

	# Page: 0 = results list, 1 = details, 2 = extra info, 3 = synopsis, 4 = reviews.
	# Every change also updates the full-screen layout, so no code path can forget it.
	@property
	def Page(self):
		return self.__dict__.get("_page", 0)

	@Page.setter
	def Page(self, value):
		self.__dict__["_page"] = value
		self.updateRichLayout()

	def updateRichLayout(self):
		if not getattr(self, "rich", False) or "castbar" not in self:
			return
		page = self.Page
		details = ("poster", "infoline", "ratinglabel", "tagline", "plotlabel", "detailslabel", "castlabel", "castbar")
		visible = set()
		if page == 0:
			# The screen title shares the header area with the results header: blank it here.
			# Before any result (searching, no match) the messages in detailslabel are shown instead.
			StaticText.setText(self["title"], "")
			if self.resultlist:
				visible.update(("menu", "resultsheader"))
			else:
				visible.add("detailslabel")
		elif page == 1:
			visible.update(details)
			if self.hasRating:
				visible.update(("ring", "ringtext"))
		else:
			visible.add("extralabel")
		if page != 0 and self.backdropFile:
			visible.add("backdrop")
		if not getattr(self, "instance", None):
			return  # Widgets not created yet: hiding a ScrollLabel now can leave it blank for good on some images.
		shown = self.__dict__.setdefault("_richShown", {})
		for name in details + ("menu", "resultsheader", "extralabel", "backdrop", "ring", "ringtext"):
			if name in visible:
				self[name].show()
				if name in SCROLL_LABELS and not shown.get(name):
					refreshScrollLabel(self[name])  # Re-lay out text that was set while hidden.
				shown[name] = True
			else:
				self[name].hide()
				shown[name] = False
		self["stars"].hide()
		self["starsbg"].hide()

	def markClosed(self):
		self.isClosed = True
		self.plotTimer.stop()
		IMDB.openScreens = max(0, IMDB.openScreens - 1)
		safeRemove(self.posterFile, self.posterBigFile)
		if self.backdropFile:
			safeRemove(self.backdropFile)

	def exit(self):
		if self.hideBigPoster():
			return

		if self.callbackNeeded:  # The poster files are removed in markClosed().
			self.close([self.callbackData, self.callbackGenre])
		else:
			self.close()

	def resetLabels(self):
		self["poster"].instance.setPixmap(None)
		self["detailslabel"].setText("")
		self["ratinglabel"].setText("")
		self["title"].setText("")
		self["castlabel"].setText("")
		self["titellabel"].setText("")
		self["extralabel"].setText("")
		self.ratingstars = -1
		self.reviews = []
		self.spoilers = False

	def skinRing(self):
		# The skin's IMDB screen places the rating ring: it takes the place of the stars and the rating text.
		# Not the instance: enigma2 creates one also for widgets the skin lacks, only skinAttributes stays empty.
		return self.nativeRing and not self.rich and bool(getattr(self["ring"], "skinAttributes", None))

	def showStars(self, show):
		# Rating graphics of the skin's IMDB screen: the stars bar, or the ring with the rating inside.
		# The full-screen layout shows its ring in updateRichLayout().
		ring = self.skinRing()
		for name in ("stars", "starsbg", "ring", "ringtext"):
			if show and name.startswith("ring") == ring:
				self[name].show()
			else:
				self[name].hide()

	def pageUp(self):
		if self.hideBigPoster():
			return

		if self.Page == 0:
			moveList(self["menu"], "moveUp")
		elif self.Page == 1:
			self["castlabel"].pageUp()
			self["detailslabel"].pageUp()
		else:  # self.Page in (2, 3, 4):
			self["extralabel"].pageUp()

	def pageDown(self):
		if self.hideBigPoster():
			return

		if self.Page == 0:
			moveList(self["menu"], "moveDown")
		elif self.Page == 1:
			self["castlabel"].pageDown()
			self["detailslabel"].pageDown()
		else:  # self.Page in (2, 3, 4):
			self["extralabel"].pageDown()

	def showMenu(self, force=False):
		# force: show the list also when Page is already 0 (a new search with several results).
		self.hideBigPoster()

		if (self.Page != 0 or force) and self.resultlist:
			self["menu"].show()
			self.showStars(False)
			self["ratinglabel"].hide()
			self["castlabel"].hide()
			self["poster"].hide()
			self["extralabel"].hide()
			self["title"].setText(_("Ambiguous results"))
			self["detailslabel"].setText(_("Please select the matching entry"))
			self["detailslabel"].show()
			self["key_blue"].setText("")
			self["key_green"].setText(_("Title Menu"))
			self["key_yellow"].setText(_("Details"))
			self["VKeyIcon"].boolean = False
			self.Page = 0

	def imdbGraphQLHeaders(self):
		headers = {
			"content-type": "application/json",
			"referer": "https://www.imdb.com/",
			"x-imdb-client-name": "imdb-web-next",
			"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36",
		}
		if self.lang:
			headers["X-Imdb-User-Language"] = self.lang
			if self.country:
				headers["X-Imdb-User-Country"] = self.country
		return headers

	def searchQueryGraphQL(self, search_term):
		search_term = dumps(search_term)
		types = "[MOVIE, TV"
		if config.plugins.imdb.showepisoderesults.value:
			types += ", TV_EPISODE"
		types += "]"
		return """
query Search {
  mainSearch(
    first: 25
    options: {
      searchTerm: %s
      type: TITLE
      includeAdult: %s
      isExactMatch: false
      titleSearchOptions: {
        type: %s
      }
    }
  ) {
    edges {
      node {
        entity {
          ... on Title {
            id
            titleText {
              text
            }
            originalTitleText {
              text
            }
            titleType {
              id
              text
            }
            releaseYear {
              year
              endYear
            }
            primaryImage {
              url
              width
              height
            }
            series {
              episodeNumber {
                episodeNumber
                seasonNumber
              }
              series {
                id
                titleText {
                  text
                }
                releaseYear {
                  year
                  endYear
                }
                plot {
                  plotText {
                    plainText
                  }
                }
                countriesOfOrigin {
                  countries(limit: 1) {
                    id
                  }
                }
              }
            }
            plot {
              plotText {
                plainText
              }
            }
            runtime {
              displayableProperty {
                value {
                  plainText
                }
              }
            }
            genres {
              genres {
                text
              }
            }
            countriesOfOrigin {
              countries(limit: 1) {
                id
              }
            }
            ratingsSummary {
              aggregateRating
              voteCount
            }
            certificate {
              rating
            }
          }
        }
      }
    }
  }
}
""" % (search_term, "true" if config.plugins.imdb.include_adult.value else "false", types)

	# Fields beyond the classic details page. Asked for in the title query; if IMDb ever
	# rejects one of them, the title is fetched again without this block.
	MORE_FIELDS = """
    metacritic {
      metascore {
        score
        reviewCount
      }
    }
    ranking: ratingsSummary {
      topRanking {
        rank
      }
    }
    meterRanking {
      currentRank
      rankChange {
        changeDirection
        difference
      }
    }
    interests(first: 8) {
      edges {
        node {
          primaryText {
            text
          }
        }
      }
    }
    parentsGuide {
      categories {
        category {
          text
        }
        severity {
          id
          text
        }
      }
    }"""

	def storylineQueryGraphQL(self, title_id, more=True):
		title_id = dumps(title_id)
		return """
query TitleStoryline {
  title(id: %s) {%s
    id
    titleText {
      text
    }
    originalTitleText {
      text
    }
    titleType {
      id
      text
    }
    releaseYear {
      year
      endYear
    }
    releaseDate {
      displayableProperty {
        value {
          plainText
        }
      }
      day
      month
      year
      country {
        text
      }
    }
    episodes {
      episodes(first: 0) {
        total
      }
      displayableSeasons(first: 0) {
        total
      }
    }
    series {
      episodeNumber {
        episodeNumber
        seasonNumber
      }
      series {
        id
        titleText {
          text
        }
      }
    }
    ratingsSummary {
      aggregateRating
      voteCount
    }
    primaryImage {
      url
      width
      height
    }
    plot {
      plotText {
        plainText
      }
    }
    genres {
      genres {
        text
      }
    }
    countriesOfOrigin {
      countries {
        id
        text
      }
    }
    spokenLanguages {
      spokenLanguages {
        id
        text
      }
    }
    runtime {
      displayableProperty {
        value {
          plainText
        }
      }
    }
    certificate {
      rating
      ratingReason
      ratingsBody {
        id
      }
    }
    wins: awardNominations(first: 0, filter: { wins: WINS_ONLY }) {
      total
    }
    nominationsExcludeWins: awardNominations(first: 0, filter: { wins: EXCLUDE_WINS }) {
      total
    }
    prestigiousAwardSummary {
      nominations
      wins
      award {
        text
      }
    }
    castV2: principalCreditsV2(
      filter: { mode: "TOP_CAST" }
      useEntitlement: false
    ) {
      grouping {
        groupingId
        text
      }
      totalCredits
      credits(limit: 18) {
        name {
          id
          nameText {
            text
          }
          primaryImage {
            url
            width
            height
          }
        }
        creditedRoles(first: 1) {
          edges {
            node {
              category {
                categoryId
                text
              }
              attributes {
                text
              }
              characters(first: 3) {
                edges {
                  node {
                    name
                  }
                }
              }
            }
          }
        }
        episodeCredits(first: 0) {
          total
          yearRange {
            year
            endYear
          }
        }
      }
    }
    crewV2: principalCreditsV2(
      filter: { mode: "DEFAULT", includeAppearances: false }
      useEntitlement: false
    ) {
      totalCredits
      grouping {
        groupingId
        text
      }
      credits(limit: 3) {
        name {
          id
          nameText {
            text
          }
          primaryImage {
            url
            width
            height
          }
        }
      }
    }
    summaries: plots(first: 1, filter: {type: SUMMARY}) {
      edges {
        node {
          author
          plotText {
            plainText
          }
        }
      }
    }
    outlines: plots(first: 1, filter: {type: OUTLINE}) {
      edges {
        node {
          plotText {
            plainText
          }
        }
      }
    }
    synopses: plots(first: 1, filter: {type: SYNOPSIS}) {
      edges {
        node {
          plotText {
            plainText
          }
        }
      }
    }
    storylineKeywords: keywords(first: 5) {
      edges {
        node {
          text
        }
      }
      total
    }
    taglines(first: 1) {
      edges {
        node {
          text
        }
      }
    }
    technicalSpecifications {
      soundMixes {
        items {
          text
        }
      }
      colorations {
        items {
          text
        }
      }
      aspectRatios {
        items {
          aspectRatio
        }
      }
    }
    trivia(first: 1, filter: { spoilers: EXCLUDE_SPOILERS }) {
      edges {
        node {
          text {
            plainText
          }
        }
      }
    }
    goofs(first: 1, filter: { spoilers: EXCLUDE_SPOILERS }) {
      edges {
        node {
          text {
            plainText
          }
        }
      }
    }
    quotes(first: 1, filter: { spoilers: EXCLUDE_SPOILERS }) {
      edges {
        node {
          displayableArticle {
            body {
              plainText
            }
          }
        }
      }
    }
    connections(first: 1) {
      edges {
        node {
          associatedTitle {
            id
            releaseYear {
              year
            }
            titleText {
              text
            }
            originalTitleText {
              text
            }
            series {
              series {
                titleText {
                  text
                }
                originalTitleText {
                  text
                }
              }
            }
          }
          category {
            text
          }
        }
      }
    }
    filmingLocations(first: 1) {
      edges {
        node {
          text
        }
      }
    }
    production: companyCredits(
      first: 3
      filter: { categories: ["production"] }
    ) {
      edges {
        node {
          company {
            companyText {
              text
            }
          }
        }
      }
    }
    featuredReviews(first: 5) {
      edges {
        node {
          authorRating
          summary {
            originalText
          }
          author {
            username {
              text
            }
          }
          text {
            originalText {
              plainText
            }
          }
          submissionDate
        }
      }
    }
    reviews(first: 0) {
      total
    }
    primaryVideos {
      edges {
        node {
          contentType {
            displayName {
              value
            }
          }
          description {
            value
          }
          name {
            value
          }
          runtime {
            value
          }
          playbackURLs {
            url
          }
          timedTextTracks {
            displayName {
              value
              language
            }
            language
            url
          }
        }
      }
    }
  }
}
""" % (title_id, self.MORE_FIELDS if more else "")

	def reviewsQueryGraphQL(self, title_id):
		title_id = dumps(title_id)
		return """
query TitleReviewsRefine {
  title(id: %s) {
    reviews(first: 25) {
      edges {
        node {
          authorRating
          summary {
            originalText
          }
          author {
            username {
              text
            }
          }
          submissionDate
          spoiler
          text {
            originalText {
              plainText
            }
          }
          helpfulness {
            upVotes
            downVotes
          }
        }
      }
    }
  }
}
""" % title_id

	def imdbGraphQLSearch(self):
		return postGraphQL(self.searchQueryGraphQL(self.eventName), headers=self.imdbGraphQLHeaders())

	def imdbGraphQLTitle(self, titleId, more=True):
		return postGraphQL(self.storylineQueryGraphQL(titleId, more), headers=self.imdbGraphQLHeaders())

	def imdbGraphQLReviews(self, titleId):
		return postGraphQL(self.reviewsQueryGraphQL(titleId), headers=self.imdbGraphQLHeaders())

	def downloadTitle(self, title, titleId, more=True):
		self["statusbar"].setText(_("Re-Query IMDb: %s...") % (title or titleId))
		self.pendingTitleId = titleId
		download = self.imdbGraphQLTitle(titleId, more)
		download.addCallback(self.IMDBparse, titleId, more).addErrback(self.http_failed)

	def gotReviews(self, response, titleId):
		if self.isClosed:
			return
		if self.reviewsPending == titleId:
			self.reviewsPending = None
		if titleId != self.titleId:  # Another title was opened meanwhile.
			return
		self["statusbar"].setText(_("Parsing reviews..."))
		self.reviewsJSON = response.content.decode("utf8")
		try:
			reviews = loads(self.reviewsJSON)['data']['title']['reviews']['edges']
		except Exception as e:
			self["statusbar"].setText(_("IMDb Reviews failed"))
			print("[IMDB] reviews failed:", str(e))
			return

		def makedate(date):
			try:
				return strftime(config.usage.date.full.value, strptime(date, "%Y-%m-%d"))
			except Exception:
				return date

		parsed = []
		for edge in reviews:
			review = edge['node']
			try:
				helpful = review['helpfulness']['upVotes']
				total = helpful + review['helpfulness']['downVotes']
				if total:
					helpful = _("%d out of %d found this helpful.") % (helpful, total)
				else:
					helpful = ""
			except Exception:
				helpful = ""
			parsed.append({
				'rating': get(review, 'authorRating'),
				'title': get(review, ('summary', 'originalText')),
				'author': get(review, ('author', 'username', 'text')),
				'date': makedate(get(review, 'submissionDate')),
				'spoiler': get(review, 'spoiler'),
				'review': get(review, ('text', 'originalText', 'plainText')),
				'helpful': helpful
			})
		self.reviews = parsed
		self["statusbar"].setText(_("IMDb Reviews parsed"))
		self.showExtras(reviews=True)

	def downloadReviews(self):
		titleId = self.titleId
		if self.reviewsPending == titleId:  # Key pressed again before the answer came.
			return
		self.reviewsPending = titleId
		self["statusbar"].setText(_("Downloading reviews..."))

		def failed(failure):
			if not self.isClosed and self.reviewsPending == titleId:
				self.reviewsPending = None
			self.http_failed(failure)
		self.imdbGraphQLReviews(titleId).addCallbacks(self.gotReviews, failed, callbackArgs=(titleId,))

	def IMDBparse(self, response, titleId=None, more=False):
		if self.isClosed or (titleId and titleId != self.pendingTitleId):
			return  # Screen closed, or the user has already picked another title: drop this stale answer.
		self["statusbar"].setText(_("IMDb Re-Download completed"))
		self.json = response.content.decode("utf8")
		try:
			body = loads(self.json)
		except Exception as e:
			print("[IMDb] json parse failed:", str(e))
			body = {}
		# IMDb may send field errors together with the title: only a missing title is a failure.
		title = (body.get("data") or {}).get("title") or {}
		error = get(body.get("errors"), "message")
		if not title and error and more and titleId:
			print("[IMDb] title query with the extra fields failed, retrying without:", error[:300])
			self.downloadTitle(self.eventName, titleId, more=False)
			return
		if not title and error:
			self["detailslabel"].setText(_("IMDb title failed!"))
			self["statusbar"].setText(_("IMDb Download failed") + ": " + error[:120])
			print("[IMDb] error getting title", self.json[:1000])
			return
		if error:
			print("[IMDb] title query field errors:", error[:300])

		if not title:
			self["detailslabel"].setText(_("No details found."))
			self["statusbar"].setText(_("IMDb details unavailable"))
			return

		lang = translationLanguage()
		texts = self.translatableTexts(title) if lang else {}
		if texts:
			# Translating is a series of blocking HTTP requests: keep it out of the GUI thread.
			self["statusbar"].setText(_("Translating..."))

			def translateAll():
				return {key: imdb_translate(text, lang) for key, text in texts.items()}

			deferToThread(translateAll).addCallbacks(
				lambda translated: self.showTitle(title, translated, titleId),
				lambda failure: self.showTitle(title, {}, titleId))  # Only a failed translation: showTitle() itself runs once.
		else:
			self.showTitle(title, {}, titleId)

	@staticmethod
	def translatableTexts(title):
		texts = {
			"outline": get(title, ("plot", "plotText", "plainText")),
			"summary": get(title, ("summaries", "edges", "node", "plotText", "plainText")),
			"synopsis": get(title, ("synopses", "edges", "node", "plotText", "plainText")),
			"trivia": get(title, ("trivia", "edges", "node", "text", "plainText")),
			"goofs": get(title, ("goofs", "edges", "node", "text", "plainText")),
			"quotes": get(title, ("quotes", "edges", "node", "displayableArticle", "body", "plainText")),
		}
		for i, review in enumerate(get(title, ("featuredReviews", "edges"), []) or []):
			node = get(review, "node", {})
			texts["review_summary_%d" % i] = get(node, ("summary", "originalText"))
			texts["review_text_%d" % i] = get(node, ("text", "originalText", "plainText"))
		return {key: text for key, text in texts.items() if text}

	def showTitle(self, title, translated, titleId=None):
		if self.isClosed or (titleId and titleId != self.pendingTitleId):
			return
		Detailstext = _("No details found.")

		def tr(key, text):
			return translated.get(key) or text

		self.Page = 1
		if self.backdropFile and self.imagesFor != get(title, "id"):
			safeRemove(self.backdropFile)
			self.backdropFile = None
			if self["backdrop"].instance:
				self["backdrop"].instance.setPixmap(None)
		self.eventName = get(title, ("titleText", "text")) or self.eventName
		self.originalName = get(title, ("originalTitleText", "text"))
		self.titleId = get(title, "id") or self.titleId

		Titeltext = self.eventName
		if len(Titeltext) > 57:
			Titeltext = Titeltext[0:54] + "..."
		self["title"].setText(text2label(Titeltext))

		genreblock = get(title, ("genres", "genres"), [])
		genres_text = " | ".join(get(genre, "text") for genre in genreblock if get(genre, "text"))
		if genres_text:
			self.callbackGenre = genres_text

		details = []
		if genres_text:
			details.append(ngettext("Genre", "Genres", len(genreblock)) + ": " + genres_text)

		credits_by_cat = {}
		crew_label = {}
		crew_people = {}
		crew_credits = {}
		self.people = []  # (menu label, nameId, name) for the cast & crew list.
		self.peopleCards = []  # Photo cards for the cast & crew screen.
		self.seriesInfo = None
		self.seasonsTotal = 0
		crew = get(title, "crewV2", []) or []
		for credit in crew:
			cat = None
			names = get(credit, "credits", []) or []
			groupId = get(credit, ("grouping", "groupingId"))
			if groupId == "amzn1.imdb.concept.name_credit_category.ace5cb4c-8708-4238-9542-04641e7c8171":
				cat = "director"
				crew_label[cat] = ngettext("Director", "Directors", len(names))
			elif groupId == "amzn1.imdb.concept.name_credit_category.c84ecaff-add5-4f2e-81db-102a41881fe3":
				cat = "writer"
				crew_label[cat] = ngettext("Writer", "Writers", len(names))
			elif groupId == "amzn1.imdb.concept.name_credit_group.85198717-6c2d-481e-93a5-47858774bcce":
				cat = "creator"
				crew_label[cat] = ngettext("Creator", "Creators", len(names))
			if cat:
				credits_by_cat[cat] = ", ".join(get(name, ("name", "nameText", "text")) for name in names if get(name, ("name", "nameText", "text")))
				crew_people[cat] = [(get(name, ("name", "nameText", "text")), get(name, ("name", "id"))) for name in names]
				crew_credits[cat] = [c for c in names if get(c, ("name", "id"))]

		for cat in ("director", "creator", "writer"):
			if cat in credits_by_cat:
				details.append(crew_label[cat] + ": " + credits_by_cat[cat])
				for personName, personId in crew_people.get(cat, []):
					if personId:
						self.people.append(("%s  (%s)" % (personName, crew_label[cat]), personId, personName))
				for credit in crew_credits.get(cat, []):
					self.peopleCards.append(personCard(credit, crew_label[cat], "crew"))

		# Episode of a series: remember the series, to open it from the menu.
		seriesId = get(title, ("series", "series", "id"))
		if seriesId:
			self.seriesInfo = (seriesId, get(title, ("series", "series", "titleText", "text")))
			s = get(title, ("series", "episodeNumber", "seasonNumber"))
			e = get(title, ("series", "episodeNumber", "episodeNumber"))
			if self.seriesInfo[1]:
				line = _("Series") + ": " + self.seriesInfo[1]
				if s and e:
					line += " (S%d E%d)" % (s, e)
				details.insert(0, line)

		seasons = get(title, ("episodes", "displayableSeasons", "total"))
		self.seasonsTotal = seasons or 0
		if seasons:
			details.append(_("Seasons") + ": " + str(seasons))
		episodes = get(title, ("episodes", "episodes", "total"))
		if episodes:
			details.append(_("Episodes") + ": " + str(episodes))

		release = get(title, "releaseDate", {})
		if release:
			if self.lang.startswith("en"):
				release_text = get(release, ("displayableProperty", "value", "plainText"))
			else:
				release_parts = []
				if release.get("day"):
					release_parts.append(str(release.get("day")))
				if release.get("month"):
					release_parts.append(str(release.get("month")))
				if release.get("year"):
					release_parts.append(str(release.get("year")))
				release_text = ".".join(release_parts)
			country = get(release, ("country", "text"))
			if country:
				release_text += " (" + country + ")"
			if release_text:
				details.append(_("Release date") + ": " + release_text)

		countryblock = get(title, ("countriesOfOrigin", "countries"), [])
		countries = ", ".join(get(c, "text") for c in countryblock if get(c, "text"))
		if countries:
			details.append(ngettext("Country", "Countries", len(countryblock)) + ": " + countries)
		langblock = get(title, ("spokenLanguages", "spokenLanguages"), [])
		languages = ", ".join(get(ln, "text") for ln in langblock if get(ln, "text"))
		if languages:
			details.append(ngettext("Language", "Languages", len(langblock)) + ": " + languages)

		self.callbackData = "\n".join(details) if details else Detailstext

		self["detailslabel"].setText(text2label(self.callbackData))

		rating = get(title, ("ratingsSummary", "aggregateRating"))
		if rating:
			self.ratingstars = int(10 * round(rating, 1))
			if self.skinRing():  # The rating is in the ring: the label shows the votes.
				from .layout import formatVotes
				votes = formatVotes(get(title, ("ratingsSummary", "voteCount")))
				self["ratinglabel"].setText("%s %s" % (votes, _("votes")) if votes else "")
			else:
				self["ratinglabel"].setText("%s: %.1f / 10" % (_("IMDb rating"), rating))
			self["stars"].setValue(self.ratingstars)
			self.showStars(True)
		else:
			self.showStars(False)
			self["ratinglabel"].setText(_("no user rating yet"))

		cast = get(title, ("castV2", "credits"))
		if cast:
			def character(credit):
				char = get(credit, ("name", "nameText", "text"))
				characters = get(credit, ("creditedRoles", "edges", "node", "characters", "edges"))
				if characters:
					roles = " / ".join(get(ch, ("node", "name")) for ch in characters if get(ch, ("node", "name")))
					if roles:
						char += " " + _("as") + " " + roles
				if config.plugins.imdb.showepisodeinfo.value:
					eps = get(credit, ("episodeCredits", "total"))
					years = get(credit, ("episodeCredits", "yearRange"))
					if eps:
						char += " [" + ngettext("{n} ep", "{n} eps", eps).format(n=eps)
						year = get(years, "year")
						if year:
							char += ", " + yearRange(year, get(years, "endYear"))
						char += "]"
				return char

			Castlist = [_("Top cast") + ":"]
			castPeople = []
			castCards = []
			separator = " " + _("as") + " "
			for node in cast:
				text = character(node)
				Castlist.append(text)
				personId = get(node, ("name", "id"))
				if personId:
					castPeople.append((text, personId, get(node, ("name", "nameText", "text"))))
					castCards.append(personCard(node, text.split(separator, 1)[1] if separator in text else "", "cast"))
			self.people = castPeople + self.people
			self.peopleCards = castCards + self.peopleCards
			self.castTxt = "\n ".join(Castlist)
		else:
			self.castTxt = _("No cast list found in the database.")
		self["castlabel"].setText(text2label(self.castTxt))

		self.posterurl = get(title, ("primaryImage", "url"))
		safeRemove(self.posterFile, self.posterBigFile)  # They can be the ones of the title shown before.
		if self.posterurl:
			posterurl = self.posterurl.replace("_V1_", "_V1_QL75_UY%d_" % self["poster"].instance.size().height())
			self["statusbar"].setText(_("Downloading Movie Poster..."))
			download = downloadPage(posterurl, self.posterFile)
			download.addCallback(self.IMDBPoster).addErrback(self.http_failed)
		else:
			self.IMDBPoster("No Poster Art")

		awards = ""
		prest = get(title, "prestigiousAwardSummary")
		if prest:
			award = get(prest, ("award", "text"))
			wins = get(prest, "wins", 0)
			noms = get(prest, "nominations", 0)
			if wins:
				awards += ngettext("{n} {award} win", "{n} {award} wins", wins).format(n=wins, award=award)
			else:
				awards += ngettext("{n} {award} nomination", "{n} {award} nominations", noms).format(n=noms, award=award)
			awards += " | "
		wins = get(title, ("wins", "total"))
		noms = get(title, ("nominationsExcludeWins", "total"))
		if wins:
			awards += ngettext("{n} win", "{n} wins", wins).format(n=wins)
		if noms:
			if wins:
				awards += _(" & ")
			awards += ngettext("{n} nomination total", "{n} nominations total", noms).format(n=noms)

		outline = get(title, ("plot", "plotText", "plainText"))
		summary = get(title, ("summaries", "edges", "node", "plotText", "plainText"))
		if summary and outline and summary.startswith(outline):
			outline = ""
		outline = tr("outline", outline)
		summary = tr("summary", summary)
		if summary:
			summary_author = get(title, ("summaries", "edges", "node", "author"))
			if summary_author:
				summary += " \u2014" + summary_author
		synopsis = tr("synopsis", get(title, ("synopses", "edges", "node", "plotText", "plainText")))
		keywords = " | ".join(get(k, ("node", "text")) for k in get(title, ("storylineKeywords", "edges"), []) if get(k, ("node", "text")))
		tagline = get(title, ("taglines", "edges", "node", "text"))
		cert = get(title, ("certificate", "rating"))
		cert_reason = get(title, ("certificate", "ratingReason"))
		if cert and cert_reason:
			body = get(title, ("certificate", "ratingsBody", "id"))
			if body:
				cert_reason = body + ": " + cert_reason
			cert += " (" + cert_reason + ")"
		runtime_text = get(title, ("runtime", "displayableProperty", "value", "plainText"))
		color = get(title, ("technicalSpecifications", "colorations", "items", "text"))
		aspect = get(title, ("technicalSpecifications", "aspectRatios", "items", "aspectRatio"))
		sound = " | ".join(get(s, "text") for s in get(title, ("technicalSpecifications", "soundMixes", "items"), []) if get(s, "text"))
		locations = get(title, ("filmingLocations", "edges", "node", "text"))
		companies = ", ".join(get(node, ("node", "company", "companyText", "text")) for node in get(title, ("production", "edges"), []) if get(node, ("node", "company", "companyText", "text")))
		trivia = tr("trivia", get(title, ("trivia", "edges", "node", "text", "plainText")))
		goofs = tr("goofs", get(title, ("goofs", "edges", "node", "text", "plainText")))
		quotes = tr("quotes", get(title, ("quotes", "edges", "node", "displayableArticle", "body", "plainText")))

		connections = ""
		node = get(title, ("connections", "edges", "node"))
		if node:
			connections = get(node, ("category", "text"))
			series = get(node, ("associatedTitle", "series", "series", "titleText", "text"))
			atitle = get(node, ("associatedTitle", "titleText", "text"))
			if series:
				connections += " " + series
			if atitle:
				if series:
					connections += ":"
				connections += " " + atitle
			year = get(node, ("associatedTitle", "releaseYear", "year"))
			if year:
				connections += " (%s)" % year

		metascore = get(title, ("metacritic", "metascore", "score"))
		top = get(title, ("ranking", "topRanking", "rank"))
		if top and top > 250:  # IMDb ranks every rated title, the list ends at 250.
			top = None
		meter = get(title, ("meterRanking", "currentRank"))
		popularity = ""
		if meter:
			popularity = "#%d" % meter
			change = get(title, ("meterRanking", "rankChange", "difference"))
			direction = get(title, ("meterRanking", "rankChange", "changeDirection"))
			if change and direction in ("UP", "DOWN"):
				popularity += " (%s%d)" % ("\u25b2" if direction == "UP" else "\u25bc", change)
		rankings = []
		for label, value in (
				(_("Metascore"), metascore and "%d/100" % metascore),
				(_("IMDb Top 250"), top and "#%d" % top),
				(_("Popularity"), popularity)):
			if value:
				rankings.append(label + ": " + value)
		rankings = "\n".join(rankings)
		interests = ", ".join(get(edge, ("node", "primaryText", "text")) for edge in get(title, ("interests", "edges"), []) or [] if get(edge, ("node", "primaryText", "text")))
		# Parents guide: only the categories IMDb users rated above "None".
		guide = " | ".join("%s: %s" % (get(c, ("category", "text")), get(c, ("severity", "text")))
			for c in get(title, ("parentsGuide", "categories"), []) or []
			if get(c, ("category", "text")) and get(c, ("severity", "text")) and get(c, ("severity", "id")) != "noneVotes")

		specs = []
		for label, value in (
				(_("Certificate"), cert),
				(_("Runtime"), runtime_text),
				(_("Color"), color),
				(_("Aspect ratio"), aspect),
				(_("Sound mix"), sound)):
			if value:
				specs.append(label + ": " + value)
		specs = "\n".join(specs)

		Extralist = []
		for label, value, multiline in (
				("", awards, True),
				("", rankings, False),
				(_("Plot"), outline, True),
				(_("Storyline"), summary, True),
				(_("Tagline"), tagline, False),
				(_("Plot keywords"), keywords, False),
				(_("Interests"), interests, False),
				(_("Parents guide"), guide, False),
				("", specs, False),
				(_("Filming locations"), locations, False),
				(_("Production companies"), companies, False),
				(_("Trivia"), trivia, False),
				(_("Goofs"), goofs, False),
				(_("Quotes"), quotes.strip(), True),
				(_("Connections"), connections, False)):
			if value:
				if label:
					label += ":\n" if multiline else ": "
				Extralist.append(label + value)
				Extralist.append("")

		reviews = get(title, ("reviews", "total"))
		if reviews:
			featured = get(title, ("featuredReviews", "edges"), []) or []
			self.morereviews = len(featured) < reviews
			Extralist.append(_("User reviews") + ": " + _("%s of %s") % (len(featured), reviews))
			if len(featured):
				Extralist.append("")
				for i, review in enumerate(featured):
					review = get(review, "node", {})
					arating = get(review, "authorRating") and str(review["authorRating"]) + "/10"
					author = get(review, ("author", "username", "text"))
					date = get(review, "submissionDate")
					summary_text = tr("review_summary_%d" % i, get(review, ("summary", "originalText")))
					body_text = tr("review_text_%d" % i, get(review, ("text", "originalText", "plainText")))

					Extralist.append(" | ".join(x for x in (arating, author, date) if x))
					Extralist.append(summary_text)
					Extralist.append("")
					Extralist.append(body_text)
					Extralist.append("")
					Extralist.append("-" * 72)
					Extralist.append("")
				del Extralist[-3:]

		self.videos = []
		for video in get(title, ("primaryVideos", "edges"), []) or []:
			video = get(video, "node", {})
			typ = get(video, ("contentType", "displayName", "value"))
			desc = get(video, ("description", "value"))
			name = get(video, ("name", "value"))
			# If the name is the same as the title, use the description if
			# it appears to be a name, otherwise just use the content type.
			if name == self.eventName:
				name = desc if desc and len(desc) < 70 and desc != name else typ
			name = name or _("Video")
			runtime = get(video, ("runtime", "value"), 0) or 0
			url = bestPlaybackUrl(video)
			if not url:
				continue
			if self.eventName.lower() in name.lower():
				videoTitle = name
			else:
				videoTitle = "%s - %s" % (self.eventName, name)
			label = "%s (%d:%02d)" % (name, runtime // 60, runtime % 60) if runtime else name
			self.videos.append((label, videoTitle, url))
			for subt in get(video, "timedTextTracks", []) or []:
				if not get(subt, "url"):
					continue
				self.videos.append(("   " + (get(subt, ("displayName", "value"))
											or get(subt, ("displayName", "language"))
											or get(subt, "language")),
									videoTitle, url + "&suburi=" + get(subt, "url")))

		self.extraTxt = (_("Extra Info") + "\n\n" + "\n".join(Extralist)) if Extralist else ""
		self.extra = text2label(self.extraTxt)
		self["extralabel"].setText(self.extra)
		self["extralabel"].hide()
		self["key_blue"].setText(_("Extra Info") if self.extraTxt else "")
		self.synopsisTxt = synopsis
		self.synopsis = text2label(self.synopsisTxt)
		self["VKeyIcon"].boolean = True if self.synopsis else False
		self.updateYellow()
		self["statusbar"].setText(_("IMDb Details parsed"))
		self.fillFullScreen(title, genres_text, tagline, outline, summary)

	def showDetails(self):
		self.hideBigPoster()

		self["poster"].show()
		self["ratinglabel"].show()
		self["castlabel"].show()
		self["detailslabel"].show()

		if self.resultlist and self.Page == 0:
			cur = self.currentResult()
			if not cur:
				return
			title, titleId = cur[:2]
			self.downloadTitle(title, titleId)
			self["menu"].hide()
			self.resetLabels()
			self.Page = 1

		if self.Page in (2, 3, 4):
			self["extralabel"].hide()
			if self.ratingstars > 0:
				self["stars"].setValue(self.ratingstars)
				self.showStars(True)

			self.Page = 1
			self.updateYellow()

	def showExtras(self, synopsis=False, reviews=False):
		self.hideBigPoster()

		if self.Page == 0 or (not synopsis and not self.extra):
			return
		if self.Page == 1:
			self["extralabel"].show()
			self["detailslabel"].hide()
			self["castlabel"].hide()
			self["poster"].hide()
			self.showStars(False)
			self["ratinglabel"].hide()
		if reviews:
			if self.Page == 4:
				self.spoilers = not self.spoilers
				pos = getattr(self["extralabel"], "curPos", 0)  # openATV 8's ScrollLabel has no curPos.
			else:
				pos = 0
			reviews = []
			for review in self.reviews:
				rating = review["rating"] and str(review["rating"]) + "/10"
				author = review["author"]
				date = review["date"]
				reviews.append(" | ".join(x for x in (rating, author, date) if x))
				reviews.append(review['title'])
				reviews.append("")
				if review['spoiler']:
					reviews.append(_("** Spoiler **"))
					reviews.append("")
				if self.spoilers or not review['spoiler']:
					reviews.append(review['review'])
					reviews.append("")
				if review['helpful']:
					reviews.append(review['helpful'])
					reviews.append("")
				reviews.append("-" * 72)
				reviews.append("")
			self.reviewsTxt = "\n".join(reviews[:-3])
			self["extralabel"].setText(text2label(self.reviewsTxt))
			self["extralabel"].setPos(pos)
			if hasattr(self["extralabel"], "updateScrollbar"):  # Older ScrollLabels only; openATV 8's setPos() updates it.
				self["extralabel"].updateScrollbar()
			self.Page = 4
		else:
			self["extralabel"].setText(self.synopsis if synopsis else self.extra)
			self.Page = synopsis and 3 or 2
		self["key_yellow"].setText(_("Details"))

	def showSynopsis(self):
		self.hideBigPoster()

		if self.synopsis:
			self.showExtras(synopsis=True)

	def showReviews(self):
		self.hideBigPoster()

		if self.Page != 0 and self.morereviews:
			if not self.reviews:
				self.downloadReviews()
			else:
				self.showExtras(reviews=True)

	def updateYellow(self):
		self["key_yellow"].setText(_("Cast & crew") if self.Page == 1 and self.people else _("Details"))

	def yellowPressed(self):
		if self.hideBigPoster():
			return
		if self.Page == 1 and self.people:
			self.openPeople()
		else:
			self.showDetails()

	def openPeople(self):
		if self.peopleCards:
			from .gallery import IMDbCastGrid  # Loaded only when the cast screen is opened.
			self.session.open(IMDbCastGrid, self.eventName, self.peopleCards, self.imdbGraphQLHeaders())
			return
		if self.people:
			self.session.openWithCallback(
				self.peopleCallback,
				ChoiceBox,
				title=_("Cast & crew") + ": " + self.eventName,
				list=[(label, (personId, name)) for label, personId, name in self.people],
			)

	def peopleCallback(self, ret=None):
		if ret:
			from .extras import IMDbPerson  # Loaded only when a person is opened.
			personId, name = ret[1]
			self.session.open(IMDbPerson, personId, name, headers=self.imdbGraphQLHeaders())

	def openEpisodes(self):
		if self.titleId and self.seasonsTotal:
			from .extras import IMDbEpisodes  # Loaded only when the episode guide is opened.
			self.session.open(IMDbEpisodes, self.titleId, self.eventName, self.seasonsTotal, headers=self.imdbGraphQLHeaders())

	def openCharts(self):
		from .extras import charts  # Loaded only when the charts are opened.
		self.session.openWithCallback(self.chartCallback, ChoiceBox, title=_("IMDb charts"), list=[(name, chartType) for chartType, name in charts()])

	def chartCallback(self, ret=None):
		if ret:
			from .extras import IMDbChart
			self.session.open(IMDbChart, ret[1], ret[0], headers=self.imdbGraphQLHeaders())

	def openAbout(self):
		from .about import IMDbAbout  # Loaded only when the information is opened.
		self.session.open(IMDbAbout)

	def openSeries(self):
		if self.seriesInfo:
			self.session.open(IMDB, self.seriesInfo[1] or self.seriesInfo[0], imdbId=self.seriesInfo[0])

	def contextMenuPressed(self):
		self.hideBigPoster()

		entries = []
		if self.Page != 0:
			if self.titleId:
				entries.append((_("Image gallery"), self.openGallery))
			if self.videos:
				entries.append((_("Video gallery"), self.openVideos))
			if self.people:
				entries.append((_("Cast & crew"), self.openPeople))
			if self.seasonsTotal:
				entries.append((_("Seasons and episodes"), self.openEpisodes))
			if self.seriesInfo:
				entries.append((_("Open the series") + (": " + self.seriesInfo[1] if self.seriesInfo[1] else ""), self.openSeries))
		entries.extend((
			(_("Enter search"), self.openVirtualKeyBoard),
			(_("IMDb charts"), self.openCharts),
			(_("Setup"), self.setup),
			(_("About IMDb"), self.openAbout),
		))

		if self.titleId:
			entries.extend((
				(_("Save current Details as .json for offline use"), self.saveJsonDetails),
				(_("Save current Details as .txt"), self.saveTxtDetails),
				(_("Save current Poster and Details as .txt"), self.savePosterTxtDetails),
			))

		if isPluginInstalled("YTTrailer"):
			entries.extend((
				(_("Play Trailer"), self.openYttrailer),
				(_("Search Trailer"), self.searchYttrailer),
			))

		if isPluginInstalled("SubsSupport"):
			entries.append((_("SubsSupport search"), self.searchSubsSupport))

		for video in self.videos:
			entries.append((video[0], self.playVideo, video[1], video[2]))

		self.session.openWithCallback(
			self.menuCallback,
			ChoiceBox,
			title=_("IMDb Menu"),
			list=entries,
		)

	def menuCallback(self, ret=None):
		if ret:
			ret[1]() if len(ret) == 2 else ret[1](ret[2], ret[3])

	def playVideo(self, name, url):
		ref = eServiceReference(4097, 0, url)
		ref.setName(name)
		self.session.open(IMDbPlayer, ref)

	def savingBase(self):
		return "/home/root/logs/imdb-" + self.titleId

	def saveFinished(self, files, error=None):
		# files: what has been written. A message box, because the status line is too short for a path.
		if self.isClosed:
			return
		text = []
		if files:
			text.append(_("IMDb save completed") + ":\n" + "\n".join(files))
		if error:
			print("[IMDb] saving failed:", str(error))
			text.append(_("IMDb save failed") + ":\n" + str(error))
		from Screens.MessageBox import MessageBox
		self.session.open(MessageBox, "\n\n".join(text), MessageBox.TYPE_ERROR if error else MessageBox.TYPE_INFO, timeout=0 if error else 10)

	def saveJsonDetails(self):
		base = self.savingBase()
		files = []
		try:
			writeText(base + ".json", self.json)
			files.append(base + ".json")
			if self.reviewsJSON:
				writeText(base + "-reviews.json", self.reviewsJSON)
				files.append(base + "-reviews.json")
			if fileExists(self.posterFile):
				copy(self.posterFile, base + ".jpg")
				files.append(base + ".jpg")
		except (OSError, ValueError) as e:
			self.saveFinished(files, e)
		else:
			self.saveFinished(files)

	def saveTxtDetails(self, poster=False):
		base = self.filmPath or self.savingBase()
		files = [base + ".txt"]
		if poster and self.posterurl:
			files.append(base + ".jpg")
		text = self.detailsText()
		posterurl = self.posterurl

		def write(answer):
			if answer:
				self.writeDetails(files, text, posterurl)

		# Next to the film there can be a description or a cover from somewhere else.
		existing = [x for x in files if self.filmPath and fileExists(x)]
		if existing:
			from Screens.MessageBox import MessageBox
			self.session.openWithCallback(write, MessageBox, _("Overwrite the existing files?") + "\n\n" + "\n".join(existing), MessageBox.TYPE_YESNO, default=False)
		else:
			write(True)

	def savePosterTxtDetails(self):
		self.saveTxtDetails(True)

	def writeDetails(self, files, text, posterurl):
		# files: the text file and, if it is wanted too, the poster.
		written = []
		try:
			writeText(files[0], text)
			written.append(files[0])
			if len(files) > 1 and fileExists(self.posterBigFile):  # The big poster if we have it, otherwise download it.
				copy(self.posterBigFile, files[1])
				written.append(files[1])
		except (OSError, ValueError) as e:
			self.saveFinished(written, e)
			return
		if written == files:
			self.saveFinished(written)
			return

		def finished(error):  # None, the exception when writing failed, or the failure of the download.
			self.saveFinished(written if error else files, getattr(error, "value", error))
		# The original can have several MB, too much for the cover of a movie list.
		downloadPage(posterurl.replace("_V1_", "_V1_QL75_UY1080_"), files[1]).addBoth(finished)

	def detailsText(self):
		return (
			"%s\n"  # title
			"%s\n"  # rating
			"\n"
			"%s\n"  # details
			"\n"
			"%s\n"  # cast
			"\n"
			"%s\n"  # extra
			"%s"    # newlines & synopsis, if present
			"%s"    # newlines & reviews, if present
		) % (
			self.eventName,
			self["ratinglabel"].getText(),
			self.callbackData,
			self.castTxt,
			self.extraTxt,
			self.synopsisTxt and "\n".join(("", _("Synopsis"), "", self.synopsisTxt, "")) or "",
			self.reviewsTxt and "\n".join(("", _("User reviews"), "", self.reviewsTxt, "")) or ""
		)

	def openYttrailer(self):
		try:
			from Plugins.Extensions.YTTrailer.plugin import YTTrailer, baseEPGSelection__init__
		except ImportError:
			# Before, a failed import fell through to a NameError on baseEPGSelection__init__.
			self["statusbar"].setText(_("YTTrailer import failed"))
			return
		if baseEPGSelection__init__ is None:
			return

		ytTrailer = YTTrailer(self.session)
		ytTrailer.showTrailer(self.eventName)

	def searchYttrailer(self):
		try:
			from Plugins.Extensions.YTTrailer.plugin import YTTrailerList, baseEPGSelection__init__
		except ImportError:
			self["statusbar"].setText(_("YTTrailer import failed"))
			return
		if baseEPGSelection__init__ is None:
			return

		self.session.open(YTTrailerList, self.eventName)

	def searchSubsSupport(self):
		try:
			from Plugins.Extensions.SubsSupport.subtitles import E2SubsSeeker, SubsSearch, initSubsSettings
		except ImportError:
			self["statusbar"].setText(_("SubsSupport import failed"))
			return

		settings = initSubsSettings().search
		titles = [self.eventName]
		if self.originalName and self.originalName != self.eventName:
			titles.append(self.originalName)
		self.session.open(SubsSearch, E2SubsSeeker(self.session, settings), settings, searchTitles=titles, standAlone=True)

	def openVirtualKeyBoard(self):
		self.session.openWithCallback(
			self.gotSearchString,
			VirtualKeyBoard,
			title=_("Enter text to search for"),
			text=self.eventName
		)

	def gotSearchString(self, ret=None):
		if ret:
			self.eventName = ret
			self.Page = 0
			self.resultlist = []
			self["menu"].hide()
			self.resetLabels()
			self["ratinglabel"].show()
			self["castlabel"].show()
			self["detailslabel"].show()
			self["poster"].hide()
			self.showStars(False)
			self.getIMDB(search=True)

	def getIMDB(self, search=False):
		self.titleId = self.pendingTitleId = None
		self.originalName = ""
		self.reviewsJSON = None
		self.people = []
		self.peopleCards = []
		self.seriesInfo = None
		self.seasonsTotal = 0
		self.json = self.posterurl = None
		self.castTxt = self.extraTxt = self.synopsisTxt = self.reviewsTxt = ""
		self.extra = self.synopsis = ""
		self.videos = []
		self.morereviews = False
		self.reviews = []
		self.spoilers = False
		safeRemove(self.posterFile, self.posterBigFile)
		if not isinstance(self.eventName, str):
			self["statusbar"].setText("")
			return
		if not self.eventName:
			s = self.session.nav.getCurrentService()
			info = s and s.info()
			event = info and info.getEvent(0)  # 0 = now, 1 = next
			if event:
				self.eventName = cleanEventName(event.getEventName())
			else:
				# Without EPG only a local file (recording, film on disk) has a usable name. A live or IPTV
				# channel would only give its service reference or stream URL, which IMDb can't search.
				self.eventName = titleFromFile(self.session.nav.getCurrentlyPlayingServiceReference())
			if not self.eventName:
				# The menu entry is filled in, so the hint names it as the menu shows it in every language.
				message = _("No programme information (EPG) for this channel. Use MENU > %s.") % _("Enter search")
				self["statusbar"].setText(message)
				self["detailslabel"].setText(message)
				return

		if not search:
			if self.localpath is not None:
				self["statusbar"].setText(_("localpath is no longer supported."))
				return

			if self.imdbId:
				if self.imdbId.startswith("tt") and self.imdbId[2:].isdigit():
					self.downloadTitle(self.eventName, self.imdbId)
				else:
					self["statusbar"].setText(_("Ignoring invalid imdbId: %s") % self.imdbId)
				return

		if self.eventName:
			self["statusbar"].setText(_("Query IMDb: %s") % self.eventName)
			download = self.imdbGraphQLSearch()
			download.addCallback(self.IMDBqueryGraphQL).addErrback(self.searchFailed)

		else:
			self["statusbar"].setText(_("Couldn't get event name"))

	def IMDBqueryGraphQL(self, response):
		if self.isClosed:
			return
		self["statusbar"].setText(_("IMDb Download completed"))
		try:
			data = loads(response.content.decode("utf8"))
			searchresults = data["data"]["mainSearch"]["edges"]
		except Exception as e:
			print("[IMDB] GraphQL search parse failed:", str(e), "payload=", response.content[:500])
			self.searchSuggestions(graphQLError(response) or str(e))
			return
		self.showResults(searchresults)

	def searchFailed(self, failure):
		if self.isClosed:
			return
		self.http_failed(failure)
		self.searchSuggestions(self["statusbar"].getText())

	def searchSuggestions(self, reason):
		# Emergency search when mainSearch fails: IMDb's quick-search suggestions (English titles only).
		if self.isClosed:
			return
		print("[IMDb] search failed (%s), trying the suggestion search" % reason)

		def failed(failure):
			if not self.isClosed:
				self["detailslabel"].setText(_("IMDb query failed!"))
				self["statusbar"].setText(reason)
		deferToThread(suggestionSearch, self.eventName).addCallback(self.gotSuggestions, reason).addErrback(failed)

	def gotSuggestions(self, edges, reason):
		if self.isClosed:
			return
		if not edges:
			self["detailslabel"].setText(_("IMDb query failed!"))
			self["statusbar"].setText(reason)
			return
		self.showResults(edges)
		if len(self.resultlist) > 1:
			self["statusbar"].setText(_("IMDb search failed, showing quick-search results (English titles)"))

	def showResults(self, searchresults):
		self.resultlist = []
		self.resultMeta = {}
		titles = {}
		for edge in searchresults:
			x = get(edge, ("node", "entity"), {})
			series = get(x, ("series", "series"))
			if series:
				if not config.plugins.imdb.showepisoderesults.value:
					continue
				sid = get(series, "id")
				if sid in titles:
					i = titles[sid]
					for t in titles:
						if titles[t] >= i:
							titles[t] += 1
				else:
					title = get(series, ("titleText", "text")) or sid
					year = get(series, ("releaseYear", "year"))
					if year:
						year_text = yearRange(year, get(series, ("releaseYear", "endYear")))
					country = get(series, ("countriesOfOrigin", "countries", "id"))
					extras = []
					if year:
						extras.append(year_text)
					if country:
						extras.append(country)
					if extras:
						title += " (%s)" % "; ".join(extras)
					plot = get(series, ("plot", "plotText", "plainText"))
					self.resultlist.append((title, sid, plot))
					self.resultMeta[sid] = {
						"name": get(series, ("titleText", "text")),
						"info": [x for x in (year and year_text, country) if x],
						"plot": plot,
					}
					i = titles[sid] = len(self.resultlist)
				title = "- "
				e = get(x, ("series", "episodeNumber", "episodeNumber"))
				if e:
					s = get(x, ("series", "episodeNumber", "seasonNumber"))
					title += _("S%d E%d - ") % (s, e) if s else "E%d - " % e
			else:
				title = ""
				i = len(self.resultlist)
			title += get(x, ("titleText", "text")) or get(x, "id")
			baseTitle = title  # Before year/country are appended: the full-screen row shows them apart.
			country = get(x, ("countriesOfOrigin", "countries", "id"))
			year = get(x, ("releaseYear", "year"))
			endYear = get(x, ("releaseYear", "endYear"))
			if config.plugins.imdb.showlongmenuinfo.value:
				typ = get(x, ("titleType", "text")) or ""
				genres = "/".join(get(g, "text") for g in get(x, ("genres", "genres"), []) if get(g, "text"))
				runtime = get(x, ("runtime", "displayableProperty", "value", "plainText"))
			else:
				typ = genres = runtime = ""
			extras = []
			if year:
				extras.append(yearRange(year, endYear))
			if country:
				extras.append(country)
			if runtime:
				extras.append(runtime)
			if typ:
				extras.append(typ)
			if genres:
				extras.append(genres)
			if extras:
				title += " (%s)" % "; ".join(extras)
			plot = get(x, ("plot", "plotText", "plainText"))
			self.resultlist.insert(i, (title, get(x, "id"), plot))
			# Everything the full-screen list row shows (type, year, rating, poster thumbnail...).
			info = [get(x, ("titleType", "text"))]
			if year:
				running = not endYear and get(x, ("titleType", "id")) in ("tvSeries", "tvMiniSeries")  # The id: the text is localised.
				info.append(yearRange(year, endYear) + ("\u2013" if running else ""))
			info += [get(x, ("certificate", "rating")), get(x, ("runtime", "displayableProperty", "value", "plainText")),
				", ".join(get(g, "text") for g in get(x, ("genres", "genres"), []) or [] if get(g, "text"))]
			self.resultMeta[get(x, "id")] = {
				"name": baseTitle,
				"info": [v for v in info if v],
				"plot": plot,
				"rating": get(x, ("ratingsSummary", "aggregateRating")),
				"votes": get(x, ("ratingsSummary", "voteCount")),
				"image": get(x, ("primaryImage", "url")),
				"imageSize": (get(x, ("primaryImage", "width")), get(x, ("primaryImage", "height"))),
			}

		Len = len(self.resultlist)
		if self.rich:
			self.richRows = [self.resultEntry(entry) for entry in self.resultlist]
			self["menu"].l.setList(self.richRows)
			self.downloadThumbs()
		else:
			self["menu"].l.setList(self.resultlist)
		if Len == 1:
			self.downloadTitle(self.resultlist[0][0], self.resultlist[0][1])
		elif Len > 1:
			self.showMenu(force=True)
		else:
			self["detailslabel"].setText(_("No IMDb match."))
			self["statusbar"].setText(_("No IMDb match:") + ' ' + self.eventName)

	def currentResult(self):
		# The selected (title, id, plot), whatever the list content type returns from getCurrent().
		index = listIndex(self["menu"])
		if index is not None and 0 <= index < len(self.resultlist):
			return self.resultlist[index]
		return None

	def searchPlot(self):
		if self.rich:
			self.richSearchPlot()
			return
		cur = self.currentResult()
		if cur:
			self["statusbar"].setText(cur[2] or "")  # The original; the translation follows.
			self.startPlotTranslation()

	def startPlotTranslation(self):
		# Translate only once the cursor rests: every step used to start a request.
		self.plotTimer.stop()
		if translationLanguage():
			self.plotTimer.start(400, True)

	def translatePlot(self):
		if self.isClosed or self.Page != 0:
			return
		cur = self.currentResult()
		lang = translationLanguage()
		if not cur or not lang:
			return
		titleId = cur[1]
		if self.rich:
			meta = self.resultMeta.get(titleId, {})
			plot = meta.get("plot")
			if not plot or meta.get("plotTranslated"):
				return

			def done(translated):
				if translated and translated != plot:
					meta["plotTranslated"] = translated
					self.refreshResult(titleId)
		else:
			plot = cur[2]
			if not plot:
				return

			def done(translated):
				# Shown only if the cursor is still on the same entry.
				if self.isClosed:
					return
				current = self.currentResult()
				if self.Page == 0 and current and current[1] == titleId:
					self["statusbar"].setText(translated)
		deferToThread(imdb_translate, plot, lang).addCallbacks(done, lambda failure: print("[IMDb] plot translation:", failure.getErrorMessage()))

	# ----- full-screen details -----
	def fillFullScreen(self, title, genres_text, tagline, outline, summary):
		# Extra widgets of the full-screen layout; harmless with other skins (no such widgets there).
		from .layout import formatVotes, ringColour
		info = [get(title, ("titleType", "text"))]
		year = get(title, ("releaseYear", "year"))
		if year:
			info.append(yearRange(year, get(title, ("releaseYear", "endYear"))))
		info += [get(title, ("certificate", "rating")), get(title, ("runtime", "displayableProperty", "value", "plainText")), genres_text.replace(" | ", ", ")]
		self["infoline"].setText(text2label(" \u2022 ".join(x for x in info if x)))
		rating = get(title, ("ratingsSummary", "aggregateRating"))
		self.hasRating = bool(rating)
		if rating:
			votes = formatVotes(get(title, ("ratingsSummary", "voteCount")))
			if self.rich:  # The skin's own IMDB screen keeps its short rating label.
				self["ratinglabel"].setText(_("User rating") + ": %.1f/10" % rating + (" (%s %s)" % (votes, _("votes")) if votes else ""))
			self["ringtext"].setText("%.1f" % rating)
			if self.nativeRing:
				if self["ring"].instance:
					from enigma import gRGB
					self["ring"].instance.setForegroundColor(gRGB(*ringColour(rating)))
				self["ring"].setValue(round(rating * 10))
		self["tagline"].setText(text2label(tagline or ""))
		plot = outline or summary or ""
		from .extras import shorten
		self["plotlabel"].setText(text2label((_("Plot") + ":\n" + shorten(plot, 330)) if plot else ""))
		if self.videos:
			self["statusbar"].setText(_("Details loaded. OK = play the trailer"))
		self.updateRichLayout()
		if self.rich and config.plugins.imdb.backdrop.value:
			self.loadImages(self.titleId, self.showBackdrop)

	def loadImages(self, titleId, callback):
		# Title images (stills, posters...), fetched once per title and kept for the gallery.
		if self.imagesFor == titleId and self.images is not None:
			callback(self.images)
			return
		from .extras import fetchTitleImages

		def done(images):
			if self.isClosed or self.titleId != titleId:
				return
			if images:  # Kept only when something came: the gallery asks again otherwise.
				self.images, self.imagesFor = images, titleId
			callback(images or [])
		fetchTitleImages(titleId, self.imdbGraphQLHeaders()).addCallback(done)

	def showBackdrop(self, images):
		# First wide still, darkened (needs Pillow) and drawn behind the details.
		from .layout import darkenImage, decodeInto, imdbImageUrl
		wide = [i for i in images if i["width"] >= i["height"] * 1.3]
		if not wide or not self["backdrop"].instance:
			return
		size = self["backdrop"].instance.size()
		w, h = size.width(), size.height()
		image = wide[0]
		titleId = self.titleId
		target = "/tmp/imdb-backdrop-%d-%s.jpg" % (self.depth, titleId)  # Per nesting level and title.

		def current():
			return not self.isClosed and self.titleId == titleId

		def downloaded(failed):
			if failed or not current():
				safeRemove(target + ".src")
				return
			deferToThread(darkenImage, target + ".src", target).addBoth(darkened)

		def darkened(ok):
			safeRemove(target + ".src")
			if ok is not True or not current():  # Failed, closed or another title meanwhile.
				safeRemove(target)
				return
			if self.backdropFile and self.backdropFile != target:
				safeRemove(self.backdropFile)
			self.backdropFile = target
			if self["backdrop"].instance:
				decodeInto(self.backdropLoad, self["backdrop"], target)
		downloadPage(imdbImageUrl(image["url"], w, h, crop=(image["width"], image["height"])), target + ".src").addBoth(downloaded)

	def paintBackdrop(self, picInfo=None):
		if self.isClosed:
			return
		ptr = self.backdropLoad.getData()
		if ptr is not None and self["backdrop"].instance:
			self["backdrop"].instance.setPixmap(ptr)
			self.updateRichLayout()
			# ScrollLabels may not take the skin's zPosition for their container: redraw the visible
			# ones so the backdrop painted underneath doesn't cover their text.
			for name in SCROLL_LABELS:
				if self.__dict__.get("_richShown", {}).get(name):
					refreshScrollLabel(self[name])

	def openGallery(self):
		if self.titleId:
			from .gallery import IMDbImageGallery  # Loaded only when the gallery is opened.
			self.session.open(IMDbImageGallery, self.titleId, self.eventName, self.imdbGraphQLHeaders(), self.images if self.imagesFor == self.titleId else None)

	def openVideos(self):
		if self.titleId:
			from .gallery import IMDbVideoGallery  # Loaded only when the gallery is opened.
			self.session.open(IMDbVideoGallery, self.titleId, self.eventName, self.imdbGraphQLHeaders(), self.videos)

	def okPressed(self):
		# OK on the details page plays the first trailer, like the full-screen hint says.
		if self.hideBigPoster():
			return
		if self.Page == 1 and self.videos:
			video = self.videos[0]
			self.playVideo(video[1], video[2])
		else:
			self.showDetails()

	# ----- full-screen results list -----
	def resultEntry(self, entry):
		from enigma import RT_HALIGN_LEFT, RT_HALIGN_RIGHT, RT_VALIGN_CENTER, RT_VALIGN_TOP, RT_WRAP
		from Components.MultiContent import MultiContentEntryPixmapAlphaBlend, MultiContentEntryText
		from .layout import formatVotes, scaler
		s = scaler()
		titleId = entry[1]
		meta = self.resultMeta.get(titleId, {})
		name = meta.get("name") or entry[0]
		plot = meta.get("plotTranslated") or meta.get("plot") or entry[2] or ""
		width = s(1680)
		row = [entry]
		thumb = self.thumbs.get(titleId)
		if thumb:
			row.append(MultiContentEntryPixmapAlphaBlend(pos=(s(20), s(15)), size=(s(133), s(200)), png=thumb))
		x = s(175)
		rating = meta.get("rating")
		ratingText = ""
		if rating:
			ratingText = stars(rating)
			votes = formatVotes(meta.get("votes"))
			if votes:
				ratingText += " (%s)" % votes
		row.append(MultiContentEntryText(pos=(x, s(12)), size=(width - x - s(20), s(50)), font=0, flags=RT_HALIGN_LEFT | RT_VALIGN_CENTER, text=name, color=0xffffff, color_sel=0xffffff))
		row.append(MultiContentEntryText(pos=(x, s(66)), size=(width - x - s(300), s(40)), font=1, flags=RT_HALIGN_LEFT | RT_VALIGN_CENTER, text=" \u2022 ".join(meta.get("info", [])), color=0xb0b0b0, color_sel=0xd0d0d0))
		if ratingText:
			row.append(MultiContentEntryText(pos=(width - s(300), s(66)), size=(s(280), s(40)), font=1, flags=RT_HALIGN_RIGHT | RT_VALIGN_CENTER, text=ratingText, color=0xf5c518, color_sel=0xf5c518))
		row.append(MultiContentEntryText(pos=(x, s(112)), size=(width - x - s(20), s(105)), font=2, flags=RT_HALIGN_LEFT | RT_VALIGN_TOP | RT_WRAP, text=plot, color=0xe0e0e0, color_sel=0xffffff))
		return row

	def refreshResult(self, titleId):
		# Rebuild one row (thumbnail arrived, plot translated) without moving the selection.
		if self.isClosed or not self.rich:
			return
		rows = getattr(self, "richRows", None)
		if not rows or len(rows) != len(self.resultlist):
			return
		for i, entry in enumerate(self.resultlist):
			if entry[1] == titleId:
				rows[i] = self.resultEntry(entry)  # The listbox holds this same list object.
				try:
					self["menu"].l.invalidateEntry(i)
				except Exception:
					index = listIndex(self["menu"])
					self["menu"].l.setList(rows)
					if self["menu"].instance:
						self["menu"].instance.moveSelectionTo(index)  # Also for row 0.

	THUMB_DOWNLOADS = 3  # At the same time: keeps worker threads free for details and translations.

	def downloadThumbs(self):
		from .layout import imdbImageUrl, s
		self.thumbs = {}
		w, h = s(133), s(200)
		queue = []
		for entry in self.resultlist:
			titleId = entry[1]
			meta = self.resultMeta.get(titleId, {})
			if meta.get("image"):
				queue.append((imdbImageUrl(meta["image"], w, h, crop=meta.get("imageSize")), titleId))
		self.thumbQueue = queue  # A new search replaces the list; downloads of the old one stop.
		self.thumbSearch = getattr(self, "thumbSearch", 0) + 1  # Part of the file names: no two writers on one file.
		for _download in range(self.THUMB_DOWNLOADS):
			self.nextThumb(queue)

	def nextThumb(self, queue):
		if self.isClosed or queue is not self.thumbQueue or not queue:
			return
		url, titleId = queue.pop(0)
		filename = "/tmp/imdb-thumb-%d-%d-%s.jpg" % (self.depth, self.thumbSearch, titleId)
		downloadPage(url, filename).addBoth(self.gotThumb, titleId, filename, queue).addBoth(lambda result: self.nextThumb(queue))

	def gotThumb(self, failed, titleId, filename, queue):
		# Callback and errback (failed is then the Failure).
		if failed or self.isClosed or queue is not self.thumbQueue:
			safeRemove(filename)
			return
		from .layout import loadPixmap
		try:
			pixmap = loadPixmap(filename)
		finally:
			safeRemove(filename)
		if pixmap:
			self.thumbs[titleId] = pixmap
			self.refreshResult(titleId)

	def richSearchPlot(self):
		index = listIndex(self["menu"])
		if index is None or not self.resultlist:
			return
		self["statusbar"].setText(_("Result %d/%d") % (index + 1, len(self.resultlist)))
		self.startPlotTranslation()

	def http_failed(self, failure):
		if self.isClosed:
			return
		from requests import ConnectionError, RequestException, Timeout  # The worker has loaded requests before reporting a request failure.
		text = _("IMDb Download failed")
		if isinstance(failure.value, IMDbBlocked):
			error_message = _("IMDb blocked the request (bot check)")
		elif isinstance(failure.value, ConnectionError):
			error_message = _("connection error")
		elif isinstance(failure.value, Timeout):
			error_message = _("timeout")
		else:
			if not isinstance(failure.value, RequestException):
				text = _("IMDB Exception")
			error_message = failure.getErrorMessage()
		text += ": " + error_message
		print("[IMDb]", text)
		self["statusbar"].setText(text)  # Handled here: the error is not passed on to the Deferred.

	def IMDBPoster(self, failed, big=False):
		if self.isClosed or not self["poster"].instance:
			return
		from .layout import decodeInto
		# Keep the trailer hint of the full-screen layout (the poster comes after it).
		self["statusbar"].setText(_("Details loaded. OK = play the trailer") if self.rich and self.videos and not big else _("IMDb Details parsed"))
		if failed:
			filename = resolveFilename(SCOPE_PLUGINS, "Extensions/IMDb/no_poster.png")
		else:
			filename = self.posterBigFile if big else self.posterFile
		decodeInto(self.picload, self["poster"], filename)

	def paintPosterPixmapCB(self, picInfo=None):
		if self.isClosed:
			return
		ptr = self.picload.getData()
		if ptr is not None and self["poster"].instance:
			self["poster"].instance.setPixmap(ptr)

	def bigPoster(self):
		if not self.posterurl or self.poster_pos:
			return
		localfile = self.posterBigFile
		if fileExists(localfile):
			self.IMDBPosterBig()
			return
		# Get a poster size to fit the skin.
		posterurl = self.posterurl.replace("_V1_", "_V1_QL75_UY%d_" % self.instance.size().height())
		self["statusbar"].setText(_("Downloading Movie Poster..."))
		# print("[IMDB] downloading poster " + posterurl + " to " + localfile)
		download = downloadPage(posterurl, localfile)
		download.addCallback(self.IMDBPosterBig).addErrback(self.http_failed)

	def IMDBPosterBig(self, failed=None):
		if self.isClosed:
			return
		if failed:
			self["statusbar"].setText(str(failed))
			return
		self["statusbar"].setText(_("IMDb Details parsed"))
		self.poster_pos = (self["poster"].getPosition(), self["poster"].getSize())
		self["poster"].setZPosition(99)
		self["poster"].move(0, 0)
		self["poster"].resize(self.instance.size().width(), self.instance.size().height())
		self.IMDBPoster(None, True)
		self["poster"].show()

	def hideBigPoster(self):
		if self.poster_pos:
			if self.Page != 1:
				self["poster"].hide()
			self["poster"].move(self.poster_pos[0][0], self.poster_pos[0][1])
			self["poster"].resize(self.poster_pos[1][0], self.poster_pos[1][1])
			self.IMDBPoster(not fileExists(self.posterFile))
			self.poster_pos = None
			return True

	def setup(self):
		self.session.open(IMDbSetup)

	def createSummary(self):
		return IMDbLCDScreen


class IMDbPlayer(MoviePlayer):
	def __init__(self, session, service):
		MoviePlayer.__init__(self, session, service)
		self.skinName = "MoviePlayer"

	def leavePlayer(self):
		self.close()

	def doEofInternal(self, playing):
		self.close()

	def showMovies(self):
		pass


class IMDbLCDScreen(Screen):
	skin = """
	<screen position="0,0" size="132,64" title="IMDB Plugin">
		<widget name="headline" position="4,0" size="128,22" font="Regular;20"/>
		<widget source="parent.title" render="Label" position="6,26" size="120,34" font="Regular;14"/>
	</screen>"""

	def __init__(self, session, parent):
		Screen.__init__(self, session, parent)
		self["headline"] = Label(_("IMDb Plugin"))


class IMDbSetup(Setup):
	def __init__(self, session):
		Setup.__init__(self, session, "imdb", plugin="Extensions/IMDb", PluginLanguageDomain="IMDb")
		# Yellow is free in the setup screen: search for the current event, with the settings as they are
		# shown (also unsaved ones, to try them out; Cancel still restores the saved values).
		self["key_yellow"] = StaticText(_("IMDb search"))
		self["searchActions"] = HelpableActionMap(self, ["ColorActions"], {
			"yellow": (self.keySearch, _("Search for details from the Internet Movie Database")),
		}, prio=0)

	def createSetup(self, *args, **kwargs):
		# Also called when a setting is changed, and sets the title from setup.xml every time.
		Setup.createSetup(self, *args, **kwargs)
		self.setTitle(_("IMDb Setup") + " v" + __version__)

	def keySearch(self):
		eventinfo(self.session)

	def keySave(self):
		from .plugin import pluginlist  # Read the current registration list when saving.
		self.saveAll()
		for pl in pluginlist:
			if not pl[0].value:
				for plugin in plugins.getPlugins(pl[1].where):
					if plugin is pl[1]:
						plugins.removePlugin(plugin)

		plugins.readPluginList(resolveFilename(SCOPE_PLUGINS))
		self.close()


def eventinfo(session, eventName="", **kwargs):
	if not eventName:
		s = session.nav.getCurrentService()
		if s:
			info = s.info()
			event = info.getEvent(0)  # 0 = now, 1 = next
			eventName = event and event.getEventName() or ''
	session.open(IMDB, eventName)


def main(session, eventName="", **kwargs):
	session.open(IMDB, eventName)


def setup(session, **kwargs):
	session.open(IMDbSetup)


def movielistSearch(session, serviceref, **kwargs):
	KNOWN_EXTENSIONS2 = frozenset(('x264', '720p', '1080p', '1080i', 'PAL', 'GERMAN', 'ENGLiSH', 'WS', 'DVDRiP', 'UNRATED', 'RETAIL', 'Web-DL', 'DL', 'LD', 'MiC', 'MD', 'DVDR', 'BDRiP', 'BLURAY', 'DTS', 'UNCUT', 'ANiME', 'AC3MD', 'AC3', 'AC3D', 'TS', 'DVDSCR', 'COMPLETE', 'INTERNAL', 'DTSD', 'XViD', 'DIVX', 'DUBBED', 'LINE.DUBBED', 'DD51', 'DVDR9', 'DVDR5', 'h264', 'AVC', 'WEBHDTVRiP', 'WEBHDRiP', 'WEBRiP', 'WEBHDTV', 'WebHD', 'HDTVRiP', 'HDRiP', 'HDTV', 'ITUNESHD', 'REPACK', 'SYNC'))
	serviceHandler = eServiceCenter.getInstance()
	info = serviceHandler.info(serviceref)
	eventName = info and info.getName(serviceref) or ''
	(root, ext) = splitext(eventName)
	# splitext() keeps the dot (".720p"), the release-tag list has none: compare without it, ignoring case.
	bare = ext[1:].lower()
	if ext in KNOWN_EXTENSIONS or bare in KNOWN_EXTENSIONS or bare in {x.lower() for x in KNOWN_EXTENSIONS2}:
		eventName = sub(r"[\W_]+", ' ', root, 0)
	session.open(IMDB, eventName, savepath=filmPath(serviceref))
