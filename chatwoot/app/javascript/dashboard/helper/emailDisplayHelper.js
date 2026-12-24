// Matches an email address on its own in a piece of text.
const EMAIL_ADDRESS = /[\w.+-]+@[\w-]+(?:\.[\w-]+)+/g;

const linkAddresses = (doc, node) => {
  const text = node.nodeValue;
  const fragment = doc.createDocumentFragment();
  let from = 0;
  [...text.matchAll(EMAIL_ADDRESS)].forEach(({ 0: address, index }) => {
    const link = doc.createElement('a');
    link.setAttribute('href', `mailto:${address}`);
    link.textContent = address;
    fragment.append(text.slice(from, index), link);
    from = index + address.length;
  });
  fragment.append(text.slice(from));
  node.replaceWith(fragment);
};

/**
 * Prepares an email's HTML for the sanitizer that renders it.
 * - Trims link and image addresses: the sanitizer drops any that start with a
 *   line break, as the National Consumer Helpline writes them, which removed
 *   the button and left a link that opened nothing.
 * - Makes plain email addresses clickable, as Gmail does.
 */
export const prepareEmailHtml = html => {
  if (!html) return html;
  const doc = new DOMParser().parseFromString(html, 'text/html');

  ['href', 'src'].forEach(name => {
    doc.querySelectorAll(`[${name}]`).forEach(element => {
      element.setAttribute(name, element.getAttribute(name).trim());
    });
  });

  const walker = doc.createTreeWalker(doc.body, NodeFilter.SHOW_TEXT);
  const nodes = [];
  while (walker.nextNode()) nodes.push(walker.currentNode);
  nodes
    .filter(
      node =>
        node.nodeValue.match(EMAIL_ADDRESS) &&
        !node.parentElement.closest('a, style, script, textarea')
    )
    .forEach(node => linkAddresses(doc, node));

  return doc.documentElement.outerHTML;
};

/**
 * Link that opens this very email in Gmail. It works for people who can open
 * the inbox's own Google mailbox.
 */
export const gmailMessageUrl = (inbox, messageId) => {
  if (inbox?.provider !== 'google' || !inbox.email || !messageId) return '';
  const account = encodeURIComponent(inbox.email);
  const search = encodeURIComponent(`rfc822msgid:${messageId}`);
  return `https://mail.google.com/mail/u/?authuser=${account}#search/${search}`;
};
