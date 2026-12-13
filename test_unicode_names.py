"""Lookups must ignore Unicode normalization differences in names.

reMarkable keeps a name exactly as the device or app sent it. Names that arrive
decomposed (NFD, e.g. ``u`` + U+0308) look identical to the composed form a user
types (NFC, ``ü``) but compared unequal, so such documents could not be read,
tagged, moved or deleted by name.
"""

import unicodedata
from types import SimpleNamespace

from remarkable_mcp.api import get_items_by_id, name_key

NFC_NAME = unicodedata.normalize("NFC", "Aufsatz Pünktlichkeit")
NFD_NAME = unicodedata.normalize("NFD", "Aufsatz Pünktlichkeit")


def _item(name, item_id, parent="", is_folder=False):
    return SimpleNamespace(
        VissibleName=name,
        ID=item_id,
        Parent=parent,
        ModifiedClient=None,
        is_folder=is_folder,
        tags=[],
    )


def _library():
    folder = _item(unicodedata.normalize("NFD", "Übersicht"), "folder-1", is_folder=True)
    doc = _item(NFD_NAME, "doc-1", parent="folder-1")
    twin = _item(NFD_NAME, "doc-2", parent="folder-1")
    collection = [folder, doc, twin]
    return collection, get_items_by_id(collection)


def test_forms_differ_but_keys_match():
    assert NFC_NAME != NFD_NAME
    assert name_key(NFC_NAME) == name_key(NFD_NAME)
    assert name_key("ÄÖÜ") == name_key(unicodedata.normalize("NFD", "äöü"))


def test_read_lookup_matches_decomposed_name_and_path():
    from remarkable_mcp.tools import _find_target_document

    collection, by_id = _library()
    assert _find_target_document(collection, by_id, NFC_NAME).ID == "doc-1"
    assert _find_target_document(collection, by_id, f"/Übersicht/{NFC_NAME}").ID == "doc-1"


def test_read_lookup_accepts_document_id():
    from remarkable_mcp.tools import _find_target_document

    collection, by_id = _library()
    # Same-named twin is only reachable by ID.
    assert _find_target_document(collection, by_id, "doc-2").ID == "doc-2"
    # A folder ID is not a document.
    assert _find_target_document(collection, by_id, "folder-1") is None


def test_write_lookup_matches_decomposed_name_and_accepts_id():
    from remarkable_mcp.write_tools import _resolve_document, _resolve_parent_id

    collection, by_id = _library()
    assert _resolve_document(NFC_NAME, collection, by_id).ID == "doc-1"
    assert _resolve_document("doc-2", collection, by_id).ID == "doc-2"
    assert _resolve_document("Übersicht", collection, by_id, folders_only=True).ID == "folder-1"
    assert _resolve_document("doc-1", collection, by_id, folders_only=True) is None
    assert _resolve_parent_id("/Übersicht", by_id, collection) == "folder-1"
