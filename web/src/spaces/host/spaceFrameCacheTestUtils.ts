// jsdom has no `moveBefore`; tests of the frame cache stand one in.

interface Movable {
  moveBefore?: (node: Node, child: Node | null) => void;
}

/**
 * Gives elements a `moveBefore` that, like the browser's, moves a node only within the page.
 * Returns a function that takes it away again.
 */
export function installMoveBefore(): () => void {
  const prototype = Element.prototype as Element & Movable;
  prototype.moveBefore = function moveBefore(this: Element, node: Node, child: Node | null) {
    if (!this.isConnected || !node.isConnected) {
      throw new DOMException("The node is not in the page", "HierarchyRequestError");
    }
    this.insertBefore(node, child);
  };
  return () => {
    Reflect.deleteProperty(prototype, "moveBefore");
  };
}
