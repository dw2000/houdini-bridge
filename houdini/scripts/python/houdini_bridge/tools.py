"""Helpers for code sent through the bridge. They also work in hython.

    from houdini_bridge import tools
    tools.errors("/obj/geo1")     print nodes that reported errors or warnings
"""
import hou


def errors(root="/", warnings=True, limit=50):
    """Print the nodes at or under `root` that reported an error (or warning)
    on their last cook, and return them as (path, kind, message) tuples.

    Setting a parameter or wiring a node succeeds in Python even when the node
    then fails to cook, so call this after edits. It reads the result of the
    last cook and does not cook anything itself: a node that has not cooked
    since the edit reports nothing.
    """
    node = hou.node(root) if isinstance(root, str) else root
    if node is None:
        raise ValueError("No node at %r" % (root,))
    found = []
    for item in (node,) + tuple(node.allSubChildren(recurse_in_locked_nodes=False)):
        try:
            texts = [("ERROR", text) for text in item.errors()]
            if warnings:
                texts += [("WARNING", text) for text in item.warnings()]
        except hou.Error:
            continue
        found += [(item.path(), kind, " ".join(text.split())) for kind, text in texts]
    for path, kind, text in found[:limit]:
        print("%s %s: %s" % (kind, path, text))
    if len(found) > limit:
        print("... and %d more" % (len(found) - limit))
    if not found:
        print("No errors%s at or under %s" % (" or warnings" if warnings else "", node.path()))
    return found

