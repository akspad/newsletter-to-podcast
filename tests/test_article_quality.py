"""Offline regression checks for article selection, attribution and narration."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from bs4 import BeautifulSoup

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import preview
from article_scope import article_scope
from substack import Substack, html_to_text


TITLE = 'Garden notes'
FIRST = 'A young gardener counted each flower that opened after the first summer rain.'
LAST = 'At night the bees went home and the little garden fell silent.'
PROSE = f'<p>{FIRST}</p><p>{LAST}</p>'
NASA = 'https://www.nasa.gov/aeronautics/aeronautics-stem/bga/garden/'
ELEMENTOR = f"""<div class="elementor-location-single" data-elementor-type="single-post">
<div class="elementor-widget-theme-post-title"><h1>{TITLE}</h1></div>
<div class="elementor-widget-theme-post-content post-content"><div class="elementor-widget-container">
<p>{FIRST}</p><div class="elementor" data-elementor-post-type="elementor_library">
<h2>Start your day with <em>Public Discourse</em></h2>Join our mailing list.
<a class="elementor-button" href="#elementor-action-open">Subscribe</a></div>
<h2>After sunset</h2><p>{LAST}</p></div></div>
<article><h2>Other stories</h2><p>Another article entirely.</p></article></div>"""


def read(url, html):
    with patch.object(Substack, 'get', return_value=html):
        return preview.article_text(url).split('\n', 1)


def page(body):
    return f'<article><h1>{TITLE}</h1><div class="entry-content">{body}</div></article>'


class ArticleQualityTests(unittest.TestCase):
    def test_elementor_uses_story_not_related_article_or_signup(self):
        html = f'<title>{TITLE}</title><meta name="author" content="A. Pine">' + ELEMENTOR
        intro, body = read('https://www.thepublicdiscourse.com/2026/12/123/', html)
        self.assertIn('By A. Pine.', intro)
        self.assertEqual(body, f'{FIRST} After sunset {LAST}')

    def test_elementor_requires_unambiguous_visible_matching_story(self):
        for html in (ELEMENTOR * 2, ELEMENTOR.replace(TITLE, 'Other'),
                     ELEMENTOR.replace('class="elementor-widget-theme-post-content',
                                       'hidden class="elementor-widget-theme-post-content'),
                     f'<blockquote>{ELEMENTOR}</blockquote>'):
            self.assertNotIn('post-content', article_scope(BeautifulSoup(html, 'html.parser'), TITLE).get('class', []))

    def test_tag_list_inside_byline_is_not_a_coauthor(self):
        byline = ('<div class="byline"><span class="author"><a href="/about">C. Green</a></span>'
                  '<ul><li rel="tag"><a href="/topic/fruit">Fruit</a></li></ul></div>')
        intro, _ = read('https://marginalrevolution.com/notes/', page(byline + PROSE))
        self.assertIn('By C. Green.', intro)
        self.assertNotIn('Fruit', intro)

    def test_signature_must_be_terminal_emphasized_unquoted_and_from_publisher(self):
        url = 'https://www.openculture.com/notes.html'
        bio = '<p><em>Josh Jones</em><em> is a writer and musician based in Durham, NC.</em></p>'
        for markup, expected in ((PROSE + bio, 'Josh Jones'), (bio + PROSE, 'OC'),
                                 (PROSE + '<blockquote>' + bio + '</blockquote>', 'OC'),
                                 (PROSE + bio.replace('NC.', 'Elsewhere.'), 'OC')):
            post = dict(title=TITLE, canonical_url=url, body_html=markup, publishedBylines=[{'name': 'OC'}])
            full, text = Substack('').post_text({'rss': True}, post)
            self.assertEqual(full['publishedBylines'], [{'name': expected}])
            self.assertIn('writer and musician', text)

    def test_nasa_guide_controls_removed_on_page_and_in_feed(self):
        html = f'''<p class="wp-block-paragraph" id="top"><a href="/topic">BEGINNER’S GUIDE TO AERONAUTICS</a></p>
        <h4 class="wp-block-heading">{TITLE}</h4>{PROSE}
        <div class="wp-block-nasa-blocks-related-link"><a class="button-primary" href="/">Guide to seeds</a></div>
        <p class="wp-block-paragraph"><strong><a href="#top">Return to Top</a></strong></p>
        <div class="wp-block-nasa-blocks-social-media-links"><a aria-label="Go to @NASA on social" href="/s">@NASA</a></div>
        <div class="wp-block-nasa-blocks-related-articles"><section class="hds-related-articles">
        <h2>Explore More</h2><h3>More headlines</h3></section></div>
        <div class="wp-block-nasa-blocks-topic-cards"><h2>Discover More Topics From NASA</h2>
        <a class="topic-card" href="/topics"><p>Links</p></a></div>'''
        article = f'<article><h1>{TITLE}</h1><div class="usa-article-content"><div class="entry-content">{html}</div></div></article>'
        self.assertEqual(read(NASA, article)[1], f'{FIRST} {LAST}')
        self.assertEqual(html_to_text(html, url=NASA, title=TITLE), f'{FIRST}\n{LAST}')
        control = html.replace('<p>Links</p></a>', '</a><p>A real contribution.</p>')
        self.assertIn('A real contribution.', html_to_text(control, url=NASA))
        self.assertIn('More headlines', html_to_text(html, url='https://www.nasa.gov/other/'))

    def test_earthsky_nested_caption_and_inline_appeal(self):
        url = 'https://earthsky.org/garden/'
        html = f'''<figure class="wp-block-image"><img src="/photo"><figcaption class="wp-element-caption">
        <figcaption class="wp-element-caption">New shoots.</figcaption></figcaption></figure>
        <p class="wp-block-paragraph">{FIRST} <strong><a href="https://helpsupportearthsky.org/">Donate to EarthSky</a></strong></p>
        <p class="wp-block-paragraph"><a href="https://earthsky.org/other/">Read more: Another garden</a></p>
        <p class="wp-block-paragraph">{LAST} <a href="https://earthsky.org/other/">Read more: My notes</a></p>'''
        expected = f'New shoots. {FIRST} {LAST} Read more: My notes'
        self.assertEqual(' '.join(html_to_text(html, url=url).split()), expected)
        self.assertEqual(read(url, f'<article><h1>{TITLE}</h1><div class="post-body"><div class="post">'
                                  f'<div class="post-rich-text">{html}</div></div></div></article>')[1], expected)

    def test_feed_self_links_require_terminal_position_and_matching_url(self):
        for host, label in [('www.quantamagazine.org', 'Source'), ('www.statnews.com', 'Read the rest…')]:
            url = f'https://{host}/notes/'
            link = f'<p><a href="{url}">{label}</a></p>'
            self.assertEqual(html_to_text(PROSE + link, url=url), f'{FIRST}\n{LAST}')
            for control in (link + PROSE, PROSE + link.replace('notes/', 'another/'),
                            PROSE + '<blockquote>' + link + '</blockquote>'):
                self.assertIn(label, html_to_text(control, url=url))

    def test_unwrapped_credit_requires_exact_post_and_blog(self):
        url = 'https://www.johndcook.com/blog/notes/'
        footer = f'The post <a href="{url}">{TITLE}</a> first appeared on <a href="/blog">John D. Cook</a>.'
        self.assertEqual(html_to_text(PROSE + footer, title=TITLE, url=url), f'{FIRST}\n{LAST}')
        for changed in (footer + PROSE, footer.replace('notes/', 'other/'), footer.replace(TITLE, 'Other title')):
            self.assertIn('first appeared', html_to_text(PROSE + changed, title=TITLE, url=url))

    def test_grist_feed_drops_related_cards_and_credit_only(self):
        url = 'https://grist.org/news/garden/'
        card = '''<div class="wp-block-in-article-recirc"><article class="in-article-recirc">
        <span class="in-article-recirc__label">Read Next</span>
        <a class="in-article-recirc__title-link" href="/other/">Other story</a></article></div>'''
        footer = (f'<p class="grist-story-credit">This story was originally published by <a href="/">Grist</a> '
                  f'with the headline <a href="{url}">{TITLE}</a> on Dec 4, 2026.</p>')
        html = f'<p>{FIRST}</p>{card}<p>{LAST}</p>{footer}'
        self.assertEqual(html_to_text(html, url=url, title=TITLE), f'{FIRST}\n{LAST}')
        self.assertIn('Read Next', html_to_text('<blockquote>' + html + '</blockquote>', url=url))
        self.assertIn('originally published', html_to_text(html, url=url, title='Different'))

    def test_kottke_tag_list_and_loc_subscription_preserve_similar_prose(self):
        cases = [('https://kottke.org/notes/', '<p><strong>Tags:</strong> <a href="/tag/soil">soil</a></p>', 'Tags:'),
                 ('https://blogs.loc.gov/loc/test/', '<div class="et_pb_text"><div class="et_pb_text_inner">'
                  '<p><a href="https://public.govdelivery.com/accounts/USLOC/subscriber/new">Subscribe</a>'
                  ' to the blog— it’s free!</p></div></div>', 'Subscribe')]
        for url, footer, label in cases:
            self.assertEqual(html_to_text(PROSE + footer, url=url), f'{FIRST}\n{LAST}')
            self.assertIn(label, html_to_text(footer + PROSE, url=url))

    def test_paid_article_keeps_access_notice_without_pricing(self):
        html = PROSE + '''<div class="ad-in-article"><p class="ad-label">Advertisement</p></div>
        <div class="restricted-content-breaker"><div class="restricted-content-breaker-cards">Monthly pricing</div></div>
        <div class="restricted-message-breaker"><div class="restricted-content-message">
        <p class="restricted-content-text">Subscribers only.</p>
        <a class="restricted-button" data-stat-paywall-cta="offer">Subscribe</a></div></div>'''
        self.assertEqual(read('https://www.statnews.com/notes/', page(html))[1], f'{FIRST} {LAST} Subscribers only.')

    def test_inline_captions_stay_between_paragraphs(self):
        image = '<img src="/stem"><figcaption class="wp-element-caption">Stems.</figcaption>'
        figure = f'<figure class="wp-block-image">{image}</figure>'
        cases = [
            ('https://biographic.com/notes/', '<div class="wp-block-columns"><div class="wp-block-column">'
             + figure + '</div></div><div class="cp-popup-container"><div class="cpro-form-container">Donate!</div></div>'),
            ('https://eos.org/notes/', f'<div class="wp-block-image"><figure>{image}</figure></div>'),
            ('https://yaleclimateconnections.org/notes/', figure + '<section class="below-content widget republication_tracker_tool">'
             '<button class="republication-tracker-tool-button">Copy</button><div class="message">Republish</div></section>'),
            ('https://www.noemamag.com/notes/', '<figure class="wp-block-video"><video src="/movie"></video>'
             '<figcaption class="wp-element-caption">Stems.</figcaption></figure>'
             '<div class="eos-subscribe-push"><a href="https://shop.noemamag.com/">Subscribe</a></div>'),
            ('https://grist.org/notes/', '<div class="article-body"><figure class="wp-block-ups-image">'
             '<div class="wp-block-ups-image-inner"><img src="/stem"><figcaption>Stems.</figcaption></div></figure></div>'),
        ]
        for url, widget in cases:
            with self.subTest(url=url):
                self.assertEqual(read(url, page(f'<p>{FIRST}</p>{widget}<p>{LAST}</p>'))[1], f'{FIRST} Stems. {LAST}')

    def test_editorial_notes_and_gallery_exclude_series_ads(self):
        url = 'https://www.propublica.org/notes/'
        html = f'''<article><h1>{TITLE}</h1><div class="article-body"><div class="entry-content"><p>{FIRST}</p>
        <figure class="wp-block-gallery"><div class="p-gallery__row"><figure class="wp-block-image"><img src="/stem">
        <figcaption class="attribution">Stems.</figcaption></figure></div></figure>
        <aside class="wp-block-propublica-aside"><p class="wp-block-paragraph">Garden resources.</p></aside>
        <aside class="wp-block-propublica-series-promo-body"><p>Series ad.</p></aside><p>{LAST}</p></div></div></article>'''
        self.assertEqual(read(url, html)[1], f'{FIRST} Stems. Garden resources. {LAST}')

    def test_body_selection_keeps_captions_but_not_surrounding_links(self):
        for url, opening, closing, figure in [
            ('https://www.sciencenews.org/article/notes', '<div class="rich-text rich-text--with-sidebar">', '</div>',
             '<figure class="wp-block-image"><img src="/stem"><figcaption class="wp-element-caption">'
             '<span class="caption">Stems.</span></figcaption></figure>'),
            ('https://www.atlasobscura.com/articles/notes', '<section class="ArticleBody" id="article-body">', '</section>',
             '<figure class="contains-caption"><img src="/stem"><figcaption class="caption structured-caption">'
             'Stems.</figcaption></figure>'),
        ]:
            with self.subTest(url=url):
                html = (f'<article><h1>{TITLE}</h1>{opening}<p class="wp-block-paragraph">{FIRST}</p>'
                        f'{figure}<p>{LAST}</p>{closing}<p>Elsewhere on this site.</p></article>')
                self.assertEqual(read(url, html)[1], f'{FIRST} Stems. {LAST}')

    def test_bbc_weather_omits_hidden_caption_label(self):
        content = f"""<p>{FIRST}</p><div data-testid="image"><figure><img src="/stem">
        <figcaption><span class="visually-hidden">Image caption</span><p>Stems.</p></figcaption>
        </figure></div><p>{LAST}</p>"""
        html = f'<main>{page(content)}</main>'
        self.assertEqual(read('https://www.bbc.co.uk/weather/articles/notes', html)[1], f'{FIRST} Stems. {LAST}')

    def test_jstor_form_legend_does_not_leak_into_article_or_feed(self):
        url = 'https://daily.jstor.org/garden/'
        form = """<div class="daily_email_signup weekly-digest"><h4>Weekly Newsletter</h4>
        <div class="gform_wrapper"><p class="gform_required_legend">Required fields</p><form></form></div></div>"""
        html = f'<p>{FIRST}</p>{form}<p>{LAST}</p>'
        self.assertEqual(read(url, page(html))[1], f'{FIRST} {LAST}')
        self.assertEqual(html_to_text(html, url=url), f'{FIRST}\n{LAST}')
        self.assertIn('Weekly Newsletter', html_to_text(html.replace('<form></form>', ''), url=url))
