import { gmailMessageUrl, prepareEmailHtml } from '../emailDisplayHelper';

describe('prepareEmailHtml', () => {
  it('trims link and image addresses that start with a line break', () => {
    const html = prepareEmailHtml(
      '<a href="\nhttps://portal.example/remark?g=1"><img src="\nhttps://portal.example/a.gif\n"></a>'
    );
    expect(html).toContain('href="https://portal.example/remark?g=1"');
    expect(html).toContain('src="https://portal.example/a.gif"');
  });

  it('makes plain addresses clickable and leaves linked ones alone', () => {
    const html = prepareEmailHtml(
      '<td>Write to ravi@example.com, or a.b@mail.example.com.</td><a href="mailto:x@example.com">x@example.com</a>'
    );
    expect(html).toContain(
      'Write to <a href="mailto:ravi@example.com">ravi@example.com</a>, or <a href="mailto:a.b@mail.example.com">a.b@mail.example.com</a>.'
    );
    expect(html.match(/<a /g)).toHaveLength(3);
  });

  it('keeps the head styles and handles empty content', () => {
    expect(
      prepareEmailHtml(
        '<html><head><style>p{color:red}</style></head><body><p>Hi</p></body></html>'
      )
    ).toContain('<style>p{color:red}</style>');
    expect(prepareEmailHtml('')).toBe('');
  });
});

describe('gmailMessageUrl', () => {
  it('links to the email in a Google mailbox only', () => {
    const inbox = { provider: 'google', email: 'hello@example.com' };
    expect(gmailMessageUrl(inbox, 'abc@mail')).toBe(
      'https://mail.google.com/mail/u/?authuser=hello%40example.com#search/rfc822msgid%3Aabc%40mail'
    );
    expect(gmailMessageUrl({ ...inbox, provider: '' }, 'abc@mail')).toBe('');
    expect(gmailMessageUrl(inbox, null)).toBe('');
    expect(gmailMessageUrl(null, 'abc')).toBe('');
  });
});
