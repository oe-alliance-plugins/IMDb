# -*- coding: UTF-8 -*-
# Extra IMDb queries for the full-screen layout.
# Every query comes with simpler fallbacks: IMDb's public GraphQL schema is not
# documented, and one unknown field makes the whole query fail.
from json import dumps, loads
from twisted.internet.threads import deferToThread

from .ui import get, graphQLRequest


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


def fetchTitleImages(titleId, headers):
	# Deferred list of the title's images ({url, width, height, caption}), or None when the query failed.
	tid = dumps(titleId)
	queries = ["""query { title(id: %s) { images(first: %d) { total edges { node { url width height%s } } } } }""" % (tid, first, extra)
		for first, extra in ((250, " caption { plainText }"), (100, ""))]

	def accept(data):
		images = []
		for edge in get(data, ("title", "images", "edges"), []):
			n = get(edge, "node", {})
			if get(n, "url") and get(n, "width") and get(n, "height"):
				images.append({"url": n["url"], "width": n["width"], "height": n["height"], "caption": get(n, ("caption", "plainText"))})
		return images or None
	return fetchInThread(queries, headers, accept)


def shorten(text, limit):
	# Fixed labels don't scroll: cut at a word boundary and end with an ellipsis (a key shows the full text).
	text = " ".join((text or "").split())
	if len(text) <= limit:
		return text
	return text[:limit].rsplit(" ", 1)[0] + " \u2026"
