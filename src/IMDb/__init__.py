from Components.Language import language
from Tools.Directories import resolveFilename, SCOPE_PLUGINS
import gettext

PluginLanguageDomain = "IMDb"
PluginLanguagePath = "Extensions/IMDb/locale"


def localeInit():
	gettext.bindtextdomain(PluginLanguageDomain, resolveFilename(SCOPE_PLUGINS, PluginLanguagePath))


def pluginCatalog():
	# The plugin's own catalogue for the current language ({} without one); gettext caches the file.
	translation = gettext.translation(PluginLanguageDomain, resolveFilename(SCOPE_PLUGINS, PluginLanguagePath), fallback=True)
	return getattr(translation, "_catalog", {})


def _(txt):
	t = gettext.dgettext(PluginLanguageDomain, txt)
	if t == txt and txt not in pluginCatalog():
		# Only strings the plugin does not translate fall back to enigma2's catalogue: a translation equal
		# to the English text (German "Video") must not become enigma2's own one ("Bild").
		t = gettext.gettext(txt)
	return t


def ngettext(singular, plural, n):
	t = gettext.dngettext(PluginLanguageDomain, singular, plural, n)
	if t in (singular, plural) and (singular, 0) not in pluginCatalog():
		t = gettext.ngettext(singular, plural, n)
	return t


localeInit()
language.addCallback(localeInit)

__version__ = "1.4"
