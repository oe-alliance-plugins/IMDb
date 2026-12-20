# -*- coding: UTF-8 -*-
from json import dumps, loads
from os import makedirs, remove
from os.path import isdir, split, splitext
from re import escape, sub
from shutil import copy
from time import strftime, strptime
from urllib.parse import quote_plus
from twisted.internet.threads import deferToThread

from enigma import ePicLoad, eServiceCenter, eServiceReference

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


def downloadPage(url, filename, params=None, headers=None):
	# Pass headers by name: positionally they ended up in the "data" argument.
	return getPage(url, params=params, headers=headers).addCallback(savePage, filename)


def write_text(filename, text):
	dirname = split(filename)[0]
	if dirname and not isdir(dirname):
		makedirs(dirname)
	with open(filename, "w", encoding="utf-8") as f:
		f.write(text)


def postGraphQL(query, operation_name=None, variables=None, headers=None):
	# IMDb's public-facing GraphQL is brittle. In practice, the caching endpoint
	# is often more permissive than api.graphql.imdb.com for anonymous requests.
	# Keep the payload minimal and inline variables into the query string.
	payload = {
		"query": query,
	}
	headers = headers or {}
	return getPage("https://caching.graphql.imdb.com/", data=dumps(payload), headers=headers)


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


def stream_rank(url):
	# Preferred stream first: HLS, then MP4, then anything else (WebM at time of writing).
	if ".m3u8" in url:
		return 1
	if ".mp4" in url:
		return 2
	return 3


LIST_METHODS = {
	# step: (MenuList methods of newer images, older ones, eListbox move constant)
	-1: (("goLineUp",), ("up", "moveUp"), "moveUp"),
	1: (("goLineDown",), ("down", "moveDown"), "moveDown"),
	-8: (("goPageUp",), ("pageUp",), "pageUp"),
	8: (("goPageDown",), ("pageDown",), "pageDown"),
}


def list_index(menu):
	for getter in (lambda: menu.getSelectionIndex(), lambda: menu.getSelectedIndex(), lambda: menu.getCurrentIndex(), lambda: menu.instance.getCurrentIndex()):
		try:
			index = getter()
		except Exception:
			continue
		if isinstance(index, int) and not isinstance(index, bool):
			return index
	return None


def move_list(menu, step, count=None):
	# Move a MenuList selection by step rows. enigma2 images differ here (method names,
	# eListbox constants), so try every known way and keep the first one that really moves.
	# Returns (new index, how it moved) or (None, errors) for diagnostics.
	instance = menu.instance
	if not instance:
		return None, "no instance"
	if count is None:
		count = len(getattr(menu, "list", None) or [])
	before = list_index(menu)
	if count and before is not None:
		target = before + step
		target = target % count if abs(step) == 1 else max(0, min(count - 1, target))
	else:
		target = None
	names, old_names, constant = LIST_METHODS.get(step, ((), (), None))
	attempts = []
	for name in names + old_names:
		attempts.append((name, lambda name=name: getattr(menu, name)()))
	if constant:
		attempts.append(("moveSelection(%s)" % constant, lambda: instance.moveSelection(getattr(instance, constant))))
	if target is not None:
		attempts.append(("moveSelectionTo", lambda: instance.moveSelectionTo(target)))
		attempts.append(("moveToIndex", lambda: menu.moveToIndex(target)))
	errors = []
	for name, attempt in attempts:
		try:
			attempt()
		except Exception as e:
			errors.append("%s: %s" % (name, e))
			continue
		after = list_index(menu)
		if after != before or before is None:
			return after, name
		errors.append("%s: no move" % name)
	print("[IMDb] move_list failed:", "; ".join(errors))
	return None, "; ".join(errors)


# Arrow keys are in different keymap contexts on different images (openATV's newer
# keymaps add NavigationActions); bind all of them and drop the duplicate of one press.
ARROW_CONTEXTS = ["DirectionActions", "NavigationActions", "WizardActions"]


def cast_and_crew_text():
	# One place for this label (used by the yellow key, the menu and the list title).
	return _("Cast & crew")


def arrow_actions(handlers, prio=-2, contexts=None):
	from time import time
	from Components.ActionMap import ActionMap
	last = {"key": None, "time": 0.0}

	def guarded(key, handler):
		def call():
			# ActionMap treats a None result as "handled", so the key stops here either way.
			now = time()
			if last["key"] == key and now - last["time"] < 0.08:
				return  # Same press delivered by a second context.
			last["key"], last["time"] = key, now
			handler()
		return call
	actions = {key: guarded(key, handler) for key, handler in handlers.items()}
	return ActionMap(contexts or ARROW_CONTEXTS, actions, prio)


def clean_event_name(event_name):
	if not isinstance(event_name, str):
		return event_name
	event_name = event_name.replace("\x86", "").replace("\x87", "")
	# Ignore tags: trimmed and case-insensitive ("HD, Prima TV" used to keep the leading space of " Prima TV").
	for tag in config.plugins.imdb.ignore_tags.value.split(","):
		tag = tag.strip()
		if tag:
			event_name = sub(r"(?i)" + escape(tag), " ", event_name)
	return " ".join(event_name.split())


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

# High‑quality translation using Google Translate (no API key required)


TRANSLATE_CHUNK = 4000  # Characters per request; longer texts are split on paragraph/sentence boundaries.
_translateCache = {}


def _split_for_translation(text, limit=TRANSLATE_CHUNK):
	chunks = []
	while len(text) > limit:
		cut = max(text.rfind("\n", 0, limit), text.rfind(". ", 0, limit))
		cut = cut + 1 if cut > 0 else limit
		chunks.append(text[:cut])
		text = text[cut:]
	if text:
		chunks.append(text)
	return chunks


def imdb_translate(text, lang):
	# Blocking: call it from a worker thread (deferToThread), never from the GUI thread.
	if not text or not lang or lang == "en":
		return text
	key = (lang, text)
	if key in _translateCache:
		return _translateCache[key]
	try:
		from requests import post as requestsPost  # Needed only when translating.
		out = []
		for chunk in _split_for_translation(text):
			# POST keeps long synopses and reviews out of the URL (GET failed with "URI too long").
			r = requestsPost(
				"https://translate.googleapis.com/translate_a/single",
				params={"client": "gtx", "sl": "auto", "tl": lang, "dt": "t"},
				data={"q": chunk},
				timeout=10
			)
			r.raise_for_status()
			# Google returns nested lists, extract the translated text
			out.append("".join(part[0] for part in r.json()[0] if part and part[0]))
		translated = "".join(out) or text
	except Exception as e:
		print("[IMDb] translation failed:", str(e))
		return text
	if len(_translateCache) > 500:
		_translateCache.clear()
	_translateCache[key] = translated
	return translated


def translation_language():
	# Return the UI language to translate into, or None when translation is off or not needed.
	if not config.plugins.imdb.translate_texts.value:
		return None
	lang = language.getLanguage().split("_")[0]
	return lang if lang and lang != "en" else None


SCROLL_LABELS = ("detailslabel", "castlabel", "extralabel")


def person_card(credit, role, kind):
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


def refresh_scroll_label(label):
	# Set the same text again so the ScrollLabel recomputes its pages for its now-visible area.
	text = None
	for read in (lambda: label.getText(), lambda: label.message, lambda: label.text):
		try:
			text = read()
		except Exception:
			continue
		if isinstance(text, str):
			break
		text = None
	if text:
		try:
			label.setText(text)
		except Exception as e:
			print("[IMDb] refreshScrollLabel:", str(e))


def full_screen_skin():
	# The plugin's own full-screen layout (see layout.py): 1920-based, scaled to HD/FHD/WQHD/UHD.
	from .layout import C_ACCENT, C_BG, C_DIM, C_LINK, C_SEL, C_TEXT, screen_skin
	return screen_skin("IMDbFullScreen", """
	<widget name="backdrop" position="0,120" size="1920,810" zPosition="-1" alphatest="on" />
	<widget name="poster" position="85,165" size="430,645" zPosition="2" alphatest="on" />
	<widget source="title" render="Label" position="560,160" size="1280,72" font="Regular;54" valign="center" foregroundColor="%(accent)s" backgroundColor="%(bg)s" transparent="1" zPosition="2" />
	<widget name="infoline" position="560,236" size="1280,46" font="Regular;30" valign="center" foregroundColor="%(dim)s" backgroundColor="%(bg)s" transparent="1" zPosition="2" />
	<widget name="ring" position="565,298" size="80,80" alphatest="blend" zPosition="2" />
	<widget name="ringtext" position="565,298" size="80,80" font="Regular;24" halign="center" valign="center" foregroundColor="%(text)s" backgroundColor="%(bg)s" transparent="1" zPosition="3" />
	<widget name="ratinglabel" position="670,298" size="1170,42" font="Regular;31" valign="center" foregroundColor="%(text)s" backgroundColor="%(bg)s" transparent="1" zPosition="2" />
	<widget name="tagline" position="670,340" size="1170,40" font="Regular;29" valign="center" foregroundColor="%(link)s" backgroundColor="%(bg)s" transparent="1" zPosition="2" />
	<widget name="plotlabel" position="560,398" size="1280,212" font="Regular;31" foregroundColor="%(text)s" backgroundColor="%(bg)s" transparent="1" zPosition="2" />
	<widget name="detailslabel" position="560,620" size="600,295" font="Regular;29" foregroundColor="%(text)s" backgroundColor="%(bg)s" transparent="1" zPosition="2" />
	<widget name="castbar" position="1185,624" size="5,285" backgroundColor="%(link)s" zPosition="2" />
	<widget name="castlabel" position="1205,620" size="640,295" font="Regular;29" foregroundColor="%(text)s" backgroundColor="%(bg)s" transparent="1" zPosition="2" />
	<widget name="extralabel" position="85,150" size="1750,765" font="Regular;30" foregroundColor="%(text)s" backgroundColor="%(bg)s" transparent="1" zPosition="2" />
	<widget name="resultsheader" position="110,140" size="1700,70" font="Regular;46" halign="center" valign="center" foregroundColor="%(accent)s" backgroundColor="%(bg)s" transparent="1" zPosition="2" />
	<widget name="menu" position="110,225" size="1700,690" itemHeight="230" scrollbarMode="showOnDemand" backgroundColor="%(bg)s" backgroundColorSelected="%(sel)s" foregroundColor="%(text)s" foregroundColorSelected="%(text)s" transparent="1" zPosition="2" />
""" % {"accent": C_ACCENT, "bg": C_BG, "dim": C_DIM, "link": C_LINK, "sel": C_SEL, "text": C_TEXT})


class IMDB(Screen, HelpableScreen):
	openScreens = 0
	skin = """
		<screen name="IMDB" position="center,center" size="600,420" title="Internet Movie Database Details Plugin" >
			<ePixmap pixmap="skin_default/buttons/red.png" position="0,0" zPosition="0" size="140,40" transparent="1" alphatest="on" />
			<ePixmap pixmap="skin_default/buttons/green.png" position="140,0" zPosition="0" size="140,40" transparent="1" alphatest="on" />
			<ePixmap pixmap="skin_default/buttons/yellow.png" position="280,0" zPosition="0" size="140,40" transparent="1" alphatest="on" />
			<ePixmap pixmap="skin_default/buttons/blue.png" position="420,0" zPosition="0" size="140,40" transparent="1" alphatest="on" />
			<ePixmap pixmap="skin_default/buttons/key_menu.png" position="565,5" zPosition="0" size="35,25" alphatest="on" />
			<widget name="key_red" position="0,0" zPosition="1" size="140,40" font="Regular;20" valign="center" halign="center" backgroundColor="#9f1313" transparent="1" />
			<widget name="key_green" position="140,0" zPosition="1" size="140,40" font="Regular;20" valign="center" halign="center" backgroundColor="#1f771f" transparent="1" />
			<widget name="key_yellow" position="280,0" zPosition="1" size="140,40" font="Regular;20" valign="center" halign="center" backgroundColor="#a08500" transparent="1" />
			<widget name="key_blue" position="420,0" zPosition="1" size="140,40" font="Regular;20" valign="center" halign="center" backgroundColor="#18188b" transparent="1" />
			<widget source="title" render="Label" position="10,40" size="330,45" valign="center" font="Regular;22"/>
			<widget name="detailslabel" position="105,90" size="485,140" font="Regular;18" />
			<widget name="castlabel" position="10,235" size="580,155" font="Regular;18" />
			<widget name="extralabel" position="10,40" size="580,350" font="Regular;18" />
			<widget name="ratinglabel" position="340,62" size="250,20" halign="center" font="Regular;18" foregroundColor="#f0b400"/>
			<widget name="statusbar" position="10,404" size="580,16" font="Regular;16" foregroundColor="#cccccc" />
			<widget name="poster" position="4,90" size="96,140" alphatest="on" />
			<widget name="menu" position="10,115" size="580,275" zPosition="3" scrollbarMode="showOnDemand" />
			<widget name="starsbg" pixmap="/usr/lib/enigma2/python/Plugins/Extensions/IMDb/starsbar_empty.png" position="340,40" zPosition="0" size="210,21" transparent="1" alphatest="on" />
			<widget name="stars" position="340,40" size="210,21" pixmap="/usr/lib/enigma2/python/Plugins/Extensions/IMDb/starsbar_filled.png" transparent="1" />
		</screen>"""

	def __init__(self, session, eventName, callbackNeeded=False, save=False, savepath=None, localpath=None, imdbId=None):
		Screen.__init__(self, session)
		HelpableScreen.__init__(self)
		# Own full-screen layout unless the user prefers the image skin's IMDB screen.
		self.rich = config.plugins.imdb.fullscreen.value
		if self.rich:
			self.skinName = "IMDbFullScreen"
			self.skin = full_screen_skin()

		eventName = clean_event_name(eventName)

		self.eventName = eventName

		self.callbackNeeded = callbackNeeded
		self.callbackData = ""
		self.callbackGenre = ""

		# Always enable saving.
		#self.saving = save
		self.saving = True
		self.savingpath = savepath or "/home/root/logs/imdb"
		self.localpath = localpath

		self.imdbId = imdbId
		self.titleId = None
		self.pendingTitleId = None
		self.originalName = ""
		self.reviewsJSON = None
		self.people = []
		self.peopleCards = []
		self.seriesInfo = None
		self.seasonsTotal = 0
		self.isClosed = False
		self.onClose.append(self.markClosed)
		# The first IMDb screen keeps the usual /tmp/poster.jpg; screens opened on top of it
		# (from a person or an episode) get their own files so they don't overwrite it.
		depth = IMDB.openScreens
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
		self["ring"] = Pixmap()
		self["ringtext"] = Label("")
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
		# The same Up/Down also from the contexts newer images use (see arrow_actions).
		self["actionsNav"] = arrow_actions({"up": self.pageUp, "down": self.pageDown}, prio=-1, contexts=ARROW_CONTEXTS[1:])

		self.onLayoutFinish.append(self.updateRichLayout)  # First layout pass, now that the widgets exist.
		self.onLayoutFinish.append(self.getIMDB)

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
					refresh_scroll_label(self[name])  # Re-lay out text that was set while hidden.
				shown[name] = True
			else:
				self[name].hide()
				shown[name] = False
		self["stars"].hide()
		self["starsbg"].hide()

	def markClosed(self):
		self.isClosed = True
		IMDB.openScreens = max(0, IMDB.openScreens - 1)
		safeRemove(self.posterFile, self.posterBigFile)
		if self.backdropFile:
			safeRemove(self.backdropFile, self.backdropFile + ".src")

	def exit(self):
		if self.hideBigPoster():
			return

		safeRemove(self.posterFile, self.posterBigFile)
		if self.callbackNeeded:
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

	def pageUp(self):
		if self.hideBigPoster():
			return

		if self.Page == 0:
			move_list(self["menu"], -1, len(self.resultlist))
		elif self.Page == 1:
			self["castlabel"].pageUp()
			self["detailslabel"].pageUp()
		else:  # self.Page in (2, 3, 4):
			self["extralabel"].pageUp()

	def pageDown(self):
		if self.hideBigPoster():
			return

		if self.Page == 0:
			move_list(self["menu"], 1, len(self.resultlist))
		elif self.Page == 1:
			self["castlabel"].pageDown()
			self["detailslabel"].pageDown()
		else:  # self.Page in (2, 3, 4):
			self["extralabel"].pageDown()

	def showMenu(self):
		self.hideBigPoster()

		if self.Page != 0 and self.resultlist:
			self["menu"].show()
			self["stars"].hide()
			self["starsbg"].hide()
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

	def storylineQueryGraphQL(self, title_id):
		title_id = dumps(title_id)
		return """
query TitleStoryline {
  title(id: %s) {
    id
    titleText {
      text
    }
    originalTitleText {
      text
    }
    titleType {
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
""" % title_id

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
		return postGraphQL(self.searchQueryGraphQL(self.eventName), "Search", headers=self.imdbGraphQLHeaders())

	def imdbGraphQLTitle(self, titleId):
		return postGraphQL(self.storylineQueryGraphQL(titleId), "TitleStoryline", headers=self.imdbGraphQLHeaders())

	def imdbGraphQLReviews(self, titleId):
		return postGraphQL(self.reviewsQueryGraphQL(titleId), "TitleReviews", headers=self.imdbGraphQLHeaders())

	def downloadTitle(self, title, title_id):
		self["statusbar"].setText(_("Re-Query IMDb: %s...") % (title or title_id))
		self.pendingTitleId = title_id
		download = self.imdbGraphQLTitle(title_id)
		download.addCallback(self.IMDBparse, title_id).addErrback(self.http_failed)

	def gotReviews(self, response):
		if self.isClosed:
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

		for review in reviews:
			review = review['node']
			try:
				helpful = review['helpfulness']['upVotes']
				total = helpful + review['helpfulness']['downVotes']
				if total:
					helpful = _("%d out of %d found this helpful.") % (helpful, total)
				else:
					helpful = ""
			except Exception:
				helpful = ""
			self.reviews.append({
				'rating': get(review, 'authorRating'),
				'title': get(review, ('summary', 'originalText')),
				'author': get(review, ('author', 'username', 'text')),
				'date': makedate(get(review, 'submissionDate')),
				'spoiler': get(review, 'spoiler'),
				'review': get(review, ('text', 'originalText', 'plainText')),
				'helpful': helpful
			})
		self["statusbar"].setText(_("IMDb Reviews parsed"))
		self.showExtras(reviews=True)

	def downloadReviews(self):
		self["statusbar"].setText(_("Downloading reviews..."))
		download = self.imdbGraphQLReviews(self.titleId)
		download.addCallback(self.gotReviews).addErrback(self.http_failed)

	def IMDBparse(self, response, title_id=None):
		if self.isClosed or (title_id and title_id != self.pendingTitleId):
			return  # Screen closed, or the user has already picked another title: drop this stale answer.
		self["statusbar"].setText(_("IMDb Re-Download completed"))
		self.json = response.content.decode("utf8")
		if self.json.startswith('{"errors'):
			self["detailslabel"].setText(_("IMDb title failed!"))
			print("[IMDb] error getting title", self.json)
			return

		try:
			title = (loads(self.json).get("data") or {}).get("title") or {}
		except Exception as e:
			print("[IMDb] json parse failed:", str(e))
			title = {}

		if not title:
			self["detailslabel"].setText(_("No details found."))
			self["statusbar"].setText(_("IMDb details unavailable"))
			return

		lang = translation_language()
		texts = self.translatableTexts(title) if lang else {}
		if texts:
			# Translating is a series of blocking HTTP requests: keep it out of the GUI thread.
			self["statusbar"].setText(_("Translating..."))

			def translate_all():
				return {key: imdb_translate(text, lang) for key, text in texts.items()}

			deferToThread(translate_all).addCallback(
				lambda translated: self.showTitle(title, translated, title_id)
			).addErrback(lambda failure: self.showTitle(title, {}, title_id))
		else:
			self.showTitle(title, {}, title_id)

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

	def showTitle(self, title, translated, title_id=None):
		if self.isClosed or (title_id and title_id != self.pendingTitleId):
			return
		Detailstext = _("No details found.")

		def tr(key, text):
			return translated.get(key) or text

		self.Page = 1
		if self.backdropFile and self.imagesFor != get(title, "id"):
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
			credit_list = get(credit, "creditList", []) or []
			group_id = get(credit, ("grouping", "groupingId"))
			if group_id == "amzn1.imdb.concept.name_credit_category.ace5cb4c-8708-4238-9542-04641e7c8171":
				cat = "director"
				crew_label[cat] = ngettext("Director", "Directors", len(credit_list))
			elif group_id == "amzn1.imdb.concept.name_credit_category.c84ecaff-add5-4f2e-81db-102a41881fe3":
				cat = "writer"
				crew_label[cat] = ngettext("Writer", "Writers", len(credit_list))
			elif group_id == "amzn1.imdb.concept.name_credit_group.85198717-6c2d-481e-93a5-47858774bcce":
				cat = "creator"
				crew_label[cat] = ngettext("Creator", "Creators", len(credit_list))
			if cat:
				credits_by_cat[cat] = ", ".join(get(name, ("name", "nameText", "text")) for name in credit_list)
				crew_people[cat] = [(get(name, ("name", "nameText", "text")), get(name, ("name", "id"))) for name in credit_list]
				crew_credits[cat] = [c for c in credit_list if get(c, ("name", "id"))]

		for cat in ("director", "creator", "writer"):
			if cat in credits_by_cat:
				details.append(crew_label[cat] + ": " + credits_by_cat[cat])
				for person_name, person_id in crew_people.get(cat, []):
					if person_id:
						self.people.append(("%s  (%s)" % (person_name, crew_label[cat]), person_id, person_name))
				for credit in crew_credits.get(cat, []):
					self.peopleCards.append(person_card(credit, crew_label[cat], "crew"))

		# Episode of a series: remember the series, to open it from the menu.
		series_id = get(title, ("series", "series", "id"))
		if series_id:
			self.seriesInfo = (series_id, get(title, ("series", "series", "titleText", "text")))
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
			self["ratinglabel"].setText("%s: %.1f / 10" % (_("IMDb rating"), rating))
			self["stars"].show()
			self["stars"].setValue(self.ratingstars)
			self["starsbg"].show()
		else:
			self["ratinglabel"].setText(_("no user rating yet"))

		cast = get(title, ("castV2", "credits"))
		if cast:
			def character(credit):
				char = get(credit, ("name", "nameText", "text"))
				characters = get(credit, ("creditedRoles", "edges", "node", "characters", "edges"))
				if characters:
					char += " " + _("as") + " " + " / ".join(get(ch, ("node", "name")) for ch in characters)
				# if credit["attributes"]:
				#	char += " (%s)" % "; ".join(get(attr, "text") for attr in name["attributes"])
				if config.plugins.imdb.showepisodeinfo.value:
					eps = get(credit, ("episodeCredits", "total"))
					years = get(credit, ("episodeCredits", "yearRange"))
					if eps:
						char += " [" + ngettext("{n} ep", "{n} eps", eps).format(n=eps)
						year = get(years, "year")
						if year:
							char += ", %s" % year
							end_year = get(years, "endYear")
							if end_year:
								char += "-" + str(end_year)
						char += "]"
				return char

			Castlist = [_("Top cast") + ":"]
			cast_people = []
			cast_cards = []
			for node in cast:
				Castlist.append(character(node))
				person_id = get(node, ("name", "id"))
				if person_id:
					cast_people.append((character(node), person_id, get(node, ("name", "nameText", "text"))))
					cast_cards.append(person_card(node, character(node).split(" " + _("as") + " ", 1)[1] if (" " + _("as") + " ") in character(node) else "", "cast"))
			self.people = cast_people + self.people
			self.peopleCards = cast_cards + self.peopleCards
			self.castTxt = "\n ".join(Castlist)
		else:
			self.castTxt = _("No cast list found in the database.")
		self["castlabel"].setText(text2label(self.castTxt))

		self.posterurl = get(title, ("primaryImage", "url"))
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
		keywords = " | ".join(get(k, ("node", "text")) for k in get(title, ("storylineKeywords", "edges"), []))
		tagline = get(title, ("taglines", "edges", "node", "text"))
		cert = get(title, ("certificate", "rating"))
		cert_reason = get(title, ("certificate", "ratingReason"))
		if cert_reason:
			body = get(title, ("certificate", "ratingsBody", "id"))
			if body:
				cert_reason = body + ": " + cert_reason
			cert += " (" + cert_reason + ")"
		runtime_text = get(title, ("runtime", "displayableProperty", "value", "plainText"))
		color = get(title, ("technicalSpecifications", "colorations", "items", "text"))
		aspect = get(title, ("technicalSpecifications", "aspectRatios", "items", "aspectRatio"))
		sound = " | ".join(get(s, "text") for s in get(title, ("technicalSpecifications", "soundMixes", "items"), []) if get(s, "text"))
		locations = get(title, ("filmingLocations", "edges", "node", "text"))
		companies = ", ".join(get(node, ("node", "company", "companyText", "text")) for node in get(title, ("production", "edges"), []) or [])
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
				(_("Plot"), outline, True),
				(_("Storyline"), summary, True),
				(_("Tagline"), tagline, False),
				(_("Plot keywords"), keywords, False),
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
			# Prefer HLS to MP4 to whatever (WebM at time of writing).
			playback = [v for v in get(video, "playbackURLs", []) or [] if get(v, "url")]
			if not playback:
				continue
			url = min((v["url"] for v in playback), key=stream_rank)
			if self.eventName.lower() in name.lower():
				video_title = name
			else:
				video_title = "%s - %s" % (self.eventName, name)
			label = "%s (%d:%02d)" % (name, runtime // 60, runtime % 60) if runtime else name
			self.videos.append((label, video_title, url))
			for subt in get(video, "timedTextTracks", []) or []:
				if not get(subt, "url"):
					continue
				self.videos.append(("   " + (get(subt, ("displayName", "value"))
											or get(subt, ("displayName", "language"))
											or get(subt, "language")),
									video_title, url + "&suburi=" + get(subt, "url")))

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
			title, title_id, _plot = self.currentResult() if self.rich else self["menu"].getCurrent()
			self.downloadTitle(title, title_id)
			self["menu"].hide()
			self.resetLabels()
			self.Page = 1

		if self.Page in (2, 3, 4):
			self["extralabel"].hide()
			if self.ratingstars > 0:
				self["starsbg"].show()
				self["stars"].show()
				self["stars"].setValue(self.ratingstars)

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
			self["stars"].hide()
			self["starsbg"].hide()
			self["ratinglabel"].hide()
		if reviews:
			if self.Page == 4:
				self.spoilers = not self.spoilers
				pos = self["extralabel"].curPos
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
			self["extralabel"].updateScrollbar()
			self.Page = 4
		else:
			self["extralabel"].setText(self.synopsis if synopsis else self.extra)
			self.Page = synopsis and 3 or 2
		try:
			size = self["extralabel"].instance.size()
			print("[IMDb] extra page", self.Page, "text", len(self.synopsis if synopsis else self.extra or ""), "area", size.width(), size.height(), "visible", self["extralabel"].visible)
		except Exception as e:
			print("[IMDb] extra page", self.Page, "no area:", str(e))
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
		self["key_yellow"].setText(cast_and_crew_text() if self.Page == 1 and self.people else _("Details"))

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
				title=cast_and_crew_text() + ": " + self.eventName,
				list=[(label, (person_id, name)) for label, person_id, name in self.people],
			)

	def peopleCallback(self, ret=None):
		if ret:
			from .extras import IMDbPerson  # Loaded only when a person is opened.
			person_id, name = ret[1]
			self.session.open(IMDbPerson, person_id, name, headers=self.imdbGraphQLHeaders())

	def openEpisodes(self):
		if self.titleId and self.seasonsTotal:
			from .extras import IMDbEpisodes  # Loaded only when the episode guide is opened.
			self.session.open(IMDbEpisodes, self.titleId, self.eventName, self.seasonsTotal, headers=self.imdbGraphQLHeaders())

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
				entries.append((cast_and_crew_text(), self.openPeople))
			if self.seasonsTotal:
				entries.append((_("Seasons and episodes"), self.openEpisodes))
			if self.seriesInfo:
				entries.append((_("Open the series") + (": " + self.seriesInfo[1] if self.seriesInfo[1] else ""), self.openSeries))
		entries.extend((
			(_("Enter search"), self.openVirtualKeyBoard),
			(_("Setup"), self.setup),
		))

		if self.saving:
			if self.savingpath is not None and self.titleId:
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

	def saveJsonDetails(self):
		try:
			if self.savingpath is not None:
				isave = self.savingpath + "-" + self.titleId
				write_text(isave + ".json", self.json)
				if self.reviewsJSON:
					write_text(isave + "-reviews.json", self.reviewsJSON)
				try:
					copy(self.posterFile, isave + ".jpg")
				except OSError:
					pass
			self["statusbar"].setText(_("IMDb save completed") + ": " + isave + ".json")
		except Exception as e:
			print('[IMDb] saveJsonDetails exception failure:', str(e))
			self["statusbar"].setText(_("IMDb save failed") + ": " + str(e))

	def saveTxtDetails(self, poster=False):
		try:
			if self.savingpath is not None:
				get_txt = self.IMDBsavetxt(poster)
				if get_txt is not None:
					filename = self.savingpath + "-" + self.titleId + ".txt"
					write_text(filename, get_txt)
					self["statusbar"].setText(_("IMDb save completed") + ": " + filename)
				else:
					from Screens.MessageBox import MessageBox
					self.session.open(MessageBox, (_('IMDb can not get Movie Information to write to .txt file!')), MessageBox.TYPE_INFO, 10)
		except Exception as e:
			print('[IMDb] saveTxtDetails exception failure:', str(e))
			self["statusbar"].setText(_("IMDb save failed") + ": " + str(e))

	def savePosterTxtDetails(self):
		self.saveTxtDetails(True)

	def IMDBsavetxt(self, poster=False):
		if not self.titleId:
			return None

		# save the poster.jpg (big poster if we have it, otherwise get full size)
		if poster and self.posterurl:
			postersave = self.savingpath + "-" + self.titleId + ".jpg"
			dirname = split(postersave)[0]
			if dirname and not isdir(dirname):
				makedirs(dirname)
			if fileExists(self.posterBigFile):
				copy(self.posterBigFile, postersave)
			else:
				# print("[IMDB] downloading poster " + self.posterurl + " to " + postersave)
				download = downloadPage(self.posterurl, postersave)
				download.addErrback(self.http_failed)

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
			self["stars"].hide()
			self["starsbg"].hide()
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
				self.eventName = event.getEventName()
			else:
				s = self.session.nav.getCurrentlyPlayingServiceReference()
				if s:
					self.eventName = s.toString()
					self.eventName = self.eventName.split('/')
					self.eventName = self.eventName[-1]
					self.eventName = self.eventName.replace('.', ' ')
					self.eventName = self.eventName.split('-')
					self.eventName = self.eventName[0]
					if self.eventName.endswith(' '):
						self.eventName = self.eventName[:-1]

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
			download.addCallback(self.IMDBqueryGraphQL).addErrback(self.http_failed)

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
			self["detailslabel"].setText(_("IMDb query failed!"))
			print("[IMDB] GraphQL search parse failed:", str(e), "payload=", response.content[:500])
			return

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
					title = get(series, ("titleText", "text"))
					year = get(series, ("releaseYear", "year"))
					if year:
						year_text = str(year)
						end_year = get(series, ("releaseYear", "endYear"))
						if end_year:
							year_text += "-%s" % end_year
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
					title += _("S%d E%d - ") % (s, e)
			else:
				title = ""
				i = len(self.resultlist)
			title += get(x, ("titleText", "text"))
			base_title = title  # Before year/country are appended: the full-screen row shows them apart.
			country = get(x, ("countriesOfOrigin", "countries", "id"))
			year = get(x, ("releaseYear", "year"))
			end_year = get(x, ("releaseYear", "endYear"))
			if config.plugins.imdb.showlongmenuinfo.value:
				typ = get(x, ("titleType", "text")) or ""
				genres = "/".join(g["text"] for g in get(x, ("genres", "genres"), []))
				runtime = get(x, ("runtime", "displayableProperty", "value", "plainText"))
			else:
				typ = genres = runtime = ""
			extras = []
			if year:
				year_text = str(year)
				if end_year:
					year_text += "-%s" % end_year
				extras.append(year_text)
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
				if end_year:
					year_range = "-%s" % end_year
				elif get(x, ("titleType", "text")) in ("TV Series", "TV Mini Series"):
					year_range = "\u2013"  # Still running.
				else:
					year_range = ""
				info.append(str(year) + year_range)
			info += [get(x, ("certificate", "rating")), get(x, ("runtime", "displayableProperty", "value", "plainText")),
				", ".join(get(g, "text") for g in get(x, ("genres", "genres"), []) or [] if get(g, "text"))]
			self.resultMeta[get(x, "id")] = {
				"name": base_title,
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
			self.Page = 1
			self.showMenu()
		else:
			self["detailslabel"].setText(_("No IMDb match."))
			self["statusbar"].setText(_("No IMDb match:") + ' ' + self.eventName)

	def currentResult(self):
		# The selected (title, id, plot), whatever the list content type returns from getCurrent().
		index = list_index(self["menu"])
		if index is not None and 0 <= index < len(self.resultlist):
			return self.resultlist[index]
		return None

	def searchPlot(self):
		if self.rich:
			self.richSearchPlot()
			return
		cur = self["menu"].getCurrent()
		if cur:
			plot_text = cur[2]  # original text
			self["statusbar"].setText(plot_text)
			lang = translation_language()
			if lang and plot_text:
				# Translate in the background; show it only if the cursor is still on the same entry.
				def show_translated(translated, title_id=cur[1]):
					current = self["menu"].getCurrent()
					if not self.isClosed and self.Page == 0 and current and current[1] == title_id:
						self["statusbar"].setText(translated)
				deferToThread(imdb_translate, plot_text, lang).addCallback(show_translated)

	# ----- full-screen details -----
	def fillFullScreen(self, title, genres_text, tagline, outline, summary):
		# Extra widgets of the full-screen layout; harmless with other skins (no such widgets there).
		from .layout import format_votes, ring_image
		info = [get(title, ("titleType", "text"))]
		year = get(title, ("releaseYear", "year"))
		if year:
			end_year = get(title, ("releaseYear", "endYear"))
			info.append(str(year) + ("-%s" % end_year if end_year else ""))
		info += [get(title, ("certificate", "rating")), get(title, ("runtime", "displayableProperty", "value", "plainText")), genres_text.replace(" | ", ", ")]
		self["infoline"].setText(text2label(" \u2022 ".join(x for x in info if x)))
		rating = get(title, ("ratingsSummary", "aggregateRating"))
		self.hasRating = bool(rating)
		if rating:
			votes = format_votes(get(title, ("ratingsSummary", "voteCount")))
			self["ratinglabel"].setText(_("User rating") + ": %.1f/10" % rating + (" (%s %s)" % (votes, _("votes")) if votes else ""))
			self["ringtext"].setText("%d%%" % int(round(rating * 10)))
			if self["ring"].instance:
				size = self["ring"].instance.size().width()
				title_id = self.titleId

				def drawn(path):
					if path and not self.isClosed and self.titleId == title_id and self["ring"].instance:
						try:
							self["ring"].instance.setPixmapFromFile(path)
						except Exception as e:
							print("[IMDb] ring:", str(e))
				# Drawn in a worker thread (pure Python, a fraction of a second on slow boxes), then cached.
				deferToThread(ring_image, rating, size).addCallback(drawn).addErrback(lambda failure: print("[IMDb] ring:", failure.getErrorMessage()))
		self["tagline"].setText(text2label(tagline or ""))
		plot = outline or summary or ""
		from .extras import shorten
		self["plotlabel"].setText(text2label((_("Plot") + ":\n" + shorten(plot, 330)) if plot else ""))
		if self.videos:
			self["statusbar"].setText(_("Details loaded. OK = play the trailer"))
		self.updateRichLayout()
		if self.rich and config.plugins.imdb.backdrop.value:
			self.loadImages(self.titleId, self.showBackdrop)

	def loadImages(self, title_id, callback):
		# Title images (stills, posters...), fetched once per title and kept for the gallery.
		if self.imagesFor == title_id and self.images is not None:
			callback(self.images)
			return
		from .extras import fetch_in_thread
		tid = dumps(title_id)
		node = "url width height%s"
		queries = ["""query { title(id: %s) { images(first: %d) { total edges { node { %s } } } } }""" % (tid, first, node % extra)
			for first, extra in ((250, " caption { plainText }"), (100, ""))]

		def accept(data):
			edges = get(data, ("title", "images", "edges"), []) or []
			images = []
			for edge in edges:
				n = get(edge, "node", {})
				if get(n, "url") and get(n, "width") and get(n, "height"):
					images.append({"url": n["url"], "width": n["width"], "height": n["height"], "caption": get(n, ("caption", "plainText"))})
			return images or None

		def done(images):
			if self.isClosed or self.titleId != title_id:
				return
			self.images, self.imagesFor = images or [], title_id
			callback(self.images)
		fetch_in_thread(queries, self.imdbGraphQLHeaders(), accept).addCallback(done)

	def showBackdrop(self, images):
		# First wide still, darkened (needs Pillow) and drawn behind the details.
		from .layout import darken_image, imdb_image_url
		wide = [i for i in images if i["width"] >= i["height"] * 1.3]
		if not wide or not self["backdrop"].instance:
			return
		size = self["backdrop"].instance.size()
		w, h = size.width(), size.height()
		image = wide[0]
		target = "/tmp/imdb-backdrop-%d.jpg" % IMDB.openScreens
		title_id = self.titleId

		def downloaded(failed):
			if failed or self.isClosed or self.titleId != title_id:
				return
			deferToThread(darken_image, target + ".src", target).addCallback(darkened)

		def darkened(ok):
			safeRemove(target + ".src")
			if ok and not self.isClosed and self.titleId == title_id:
				self.backdropFile = target
				self.backdropLoad.setPara((w, h, 1, 1, False, 1, "#00000000"))
				self.backdropLoad.startDecode(target)
		downloadPage(imdb_image_url(image["url"], w, h, crop=(image["width"], image["height"])), target + ".src").addCallback(downloaded).addErrback(lambda failure: None)

	def paintBackdrop(self, pic_info=None):
		ptr = self.backdropLoad.getData()
		if ptr is not None and self["backdrop"].instance and not self.isClosed:
			self["backdrop"].instance.setPixmap(ptr)
			self.updateRichLayout()
			# ScrollLabels may not take the skin's zPosition for their container: redraw the visible
			# ones so the backdrop painted underneath doesn't cover their text.
			for name in SCROLL_LABELS:
				if self.__dict__.get("_richShown", {}).get(name):
					refresh_scroll_label(self[name])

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
		from .layout import format_votes, s
		title_id = entry[1]
		meta = self.resultMeta.get(title_id, {})
		name = meta.get("name") or entry[0]
		plot = meta.get("plotTranslated") or meta.get("plot") or entry[2] or ""
		width = s(1680)
		row = [entry]
		thumb = self.thumbs.get(title_id)
		if thumb:
			row.append(MultiContentEntryPixmapAlphaBlend(pos=(s(20), s(15)), size=(s(133), s(200)), png=thumb))
		x = s(175)
		rating = meta.get("rating")
		rating_text = ""
		if rating:
			rating_text = "\u2605 %.1f" % rating
			votes = format_votes(meta.get("votes"))
			if votes:
				rating_text += " (%s)" % votes
		row.append(MultiContentEntryText(pos=(x, s(12)), size=(width - x - s(20), s(50)), font=0, flags=RT_HALIGN_LEFT | RT_VALIGN_CENTER, text=name, color=0xffffff, color_sel=0xffffff))
		row.append(MultiContentEntryText(pos=(x, s(66)), size=(width - x - s(300), s(40)), font=1, flags=RT_HALIGN_LEFT | RT_VALIGN_CENTER, text=" \u2022 ".join(meta.get("info", [])), color=0xb0b0b0, color_sel=0xd0d0d0))
		if rating_text:
			row.append(MultiContentEntryText(pos=(width - s(300), s(66)), size=(s(280), s(40)), font=1, flags=RT_HALIGN_RIGHT | RT_VALIGN_CENTER, text=rating_text, color=0xf5c518, color_sel=0xf5c518))
		row.append(MultiContentEntryText(pos=(x, s(112)), size=(width - x - s(20), s(105)), font=2, flags=RT_HALIGN_LEFT | RT_VALIGN_TOP | RT_WRAP, text=plot, color=0xe0e0e0, color_sel=0xffffff))
		return row

	def refreshResult(self, title_id):
		# Rebuild one row (thumbnail arrived, plot translated) without moving the selection.
		if self.isClosed or not self.rich:
			return
		rows = getattr(self, "richRows", None)
		if not rows or len(rows) != len(self.resultlist):
			return
		for i, entry in enumerate(self.resultlist):
			if entry[1] == title_id:
				rows[i] = self.resultEntry(entry)  # The listbox holds this same list object.
				try:
					self["menu"].l.invalidateEntry(i)
				except Exception:
					index = list_index(self["menu"])
					self["menu"].l.setList(rows)
					if index and self["menu"].instance:
						self["menu"].instance.moveSelectionTo(index)

	def downloadThumbs(self):
		from .layout import imdb_image_url, s
		self.thumbs = {}
		w, h = s(133), s(200)
		for entry in self.resultlist:
			title_id = entry[1]
			meta = self.resultMeta.get(title_id, {})
			if not meta.get("image"):
				continue
			url = imdb_image_url(meta["image"], w, h, crop=meta.get("imageSize"))
			filename = "/tmp/imdb-thumb-%s.jpg" % title_id
			downloadPage(url, filename).addCallback(self.gotThumb, title_id, filename).addErrback(lambda failure: None)

	def gotThumb(self, failed, title_id, filename):
		if failed or self.isClosed:
			return
		from .layout import load_pixmap
		pixmap = load_pixmap(filename)
		safeRemove(filename)
		if pixmap:
			self.thumbs[title_id] = pixmap
			self.refreshResult(title_id)

	def richSearchPlot(self):
		index = list_index(self["menu"])
		if index is None or not self.resultlist:
			return
		self["statusbar"].setText(_("Result %d/%d") % (index + 1, len(self.resultlist)))
		cur = self.currentResult()
		lang = translation_language()
		meta = self.resultMeta.get(cur[1], {}) if cur else {}
		plot = meta.get("plot")
		if lang and plot and not meta.get("plotTranslated"):
			def done(translated, title_id=cur[1]):
				if translated and translated != plot:
					meta["plotTranslated"] = translated
					self.refreshResult(title_id)
			deferToThread(imdb_translate, plot, lang).addCallback(done)

	def http_failed(self, failure):
		from requests import ConnectionError, RequestException, Timeout  # The worker has loaded requests before reporting a request failure.
		text = _("IMDb Download failed")
		if isinstance(failure.value, ConnectionError):
			error_message = _("connection error")
		elif isinstance(failure.value, Timeout):
			error_message = _("timeout")
		else:
			if not isinstance(failure.value, RequestException):
				text = _("IMDB Exception")
			error_message = failure.getErrorMessage()
		text += ": " + error_message
		# print("[IMDB]", text)
		self["statusbar"].setText(text)
		return failure

	def IMDBPoster(self, failed, big=False):
		if self.isClosed or not self["poster"].instance:
			return
		self["statusbar"].setText(_("IMDb Details parsed"))
		if failed:
			filename = resolveFilename(SCOPE_PLUGINS, "Extensions/IMDb/no_poster.png")
		else:
			filename = big and self.posterBigFile or self.posterFile
		self.picload.setPara((self["poster"].instance.size().width(), self["poster"].instance.size().height(), 1, 1, False, 1, "#00000000"))
		self.picload.startDecode(filename)

	def paintPosterPixmapCB(self, picInfo=None):
		ptr = self.picload.getData()
		if ptr is not None:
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
		self.setTitle(_("IMDb Setup") + " v" + __version__)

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
	service_handler = eServiceCenter.getInstance()
	info = service_handler.info(serviceref)
	event_name = info and info.getName(serviceref) or ''
	(root, ext) = splitext(event_name)
	# splitext() keeps the dot (".720p"), the release-tag list has none: compare without it, ignoring case.
	bare = ext[1:].lower()
	if ext in KNOWN_EXTENSIONS or bare in KNOWN_EXTENSIONS or bare in {x.lower() for x in KNOWN_EXTENSIONS2}:
		event_name = sub(r"[\W_]+", ' ', root, 0)
	session.open(IMDB, event_name)
