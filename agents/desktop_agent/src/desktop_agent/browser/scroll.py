"""Shared DOM scrolling behavior for both browser engines."""

SCROLL_TO_BOTTOM_FUNCTION = """(anchor) => {
    if (anchor) {
        anchor.scrollIntoView({block: 'end', inline: 'nearest'});
        for (let node = anchor.parentElement; node; node = node.parentElement) {
            const overflow = window.getComputedStyle(node).overflowY;
            if (/(auto|scroll|overlay)/.test(overflow)
                    && node.scrollHeight > node.clientHeight) {
                node.scrollTop = node.scrollHeight;
                node.dispatchEvent(new Event('scroll', {bubbles: true}));
                return;
            }
        }
    }
    const root = document.scrollingElement || document.documentElement;
    root.scrollTop = root.scrollHeight;
    window.dispatchEvent(new Event('scroll'));
}"""
