# -*- coding: UTF-8 -*-
# Information screen: version, license and authors. Loaded only when it is opened from the menu.
from Components.ActionMap import HelpableActionMap
from Components.ScrollLabel import ScrollLabel
from Components.Sources.StaticText import StaticText
from Screens.HelpMenu import HelpableScreen
from Screens.Screen import Screen

from . import _, __version__


class IMDbAbout(Screen, HelpableScreen):
	# Looks like the information screens of the skin; its own skin is only used when there is none.
	skin = """
	<screen name="IMDbAbout" position="center,center" size="980,570" resolution="1280,720">
		<widget name="information" position="10,10" size="e-20,e-70" font="Regular;20" split="1" colposition="240" dividechar="|"/>
		<widget source="key_red" render="Label" position="10,e-50" size="180,40" backgroundColor="key_red" font="Regular;20" foregroundColor="key_text" halign="center" valign="center"/>
	</screen>"""

	def __init__(self, session):
		Screen.__init__(self, session)
		HelpableScreen.__init__(self)
		self.skinName = ["IMDbAbout", "Information"]
		self.setTitle(_("About IMDb"))
		if hasattr(self, "setImage"):  # not in openHDF
			self.setImage("IMDB")
		self["key_red"] = StaticText(_("Close"))
		self["information"] = ScrollLabel(self.information())
		self["actions"] = HelpableActionMap(self, ["OkCancelActions", "ColorActions", "DirectionActions"],
			{
				"ok": (self.close, _("Close")),
				"cancel": (self.close, _("Close")),
				"red": (self.close, _("Close")),
				"up": (self["information"].pageUp, _("Move up a screen")),
				"down": (self["information"].pageDown, _("Move down a screen")),
				"left": (self["information"].pageUp, _("Move up a screen")),
				"right": (self["information"].pageDown, _("Move down a screen")),
			})

	def information(self):
		def line(title, text):
			return f"{title}:|{text}"

		def lines(title, values):  # Every value has its own line, the title is only in front of the first one.
			return [line(title, values[0]), *(f"|{x}" for x in values[1:])]

		# The names of the languages are translated by enigma2, so they are not in the plugin's own catalogue.
		translators = (
			("Arabic", "mosad"),
			("Chinese", "孤独之剑"),
			("Czech", "jerry"),
			("Danish", "Danskholdet"),
			("Dutch", "Rob van der Does"),
			("Estonian", "rimas"),
			("Finnish", "Orlandox"),
			("French", "mimi74"),
			("German", "daTa deVil"),
			("Greek", "MCelliot_g"),
			("Hungarian", "Alec"),
			("Italian", "Massimo Pissarello"),
			("Lithuanian", "Vytenis P."),
			("Persian", "mehdi, persianpros"),
			("Polish", "pololoko111"),
			("Portuguese", "nunigaia"),
			("Russian", "litvcom"),
			("Serbian", "maja"),
			("Spanish", "VillaK"),
			("Turkish", "esmos"),
		)
		return "\n".join([
			_("Search for details from the Internet Movie Database"),
			"",
			line(_("Version"), __version__),
			line(_("License"), "GNU General Public License v3 (GPLv3)"),
			"",
			line(_("Author"), "Andreas Frisch"),
			*lines(_("Contributors"), ["Moritz Venn, Jason Hood, Andy Blackburn, MiLo", "prl, Twol, jbleyel, atvcaptain, Lululla, Masta2002"]),
			*lines(_("Translations"), [_(language) + ": " + name for language, name in translators]),
			"",
			line(_("Source code"), "github.com/oe-alliance-plugins/IMDb"),
			"",
			_("This is free software; you can redistribute it and/or modify it under the terms of the GNU General Public License. It is distributed without any warranty."),
		])
