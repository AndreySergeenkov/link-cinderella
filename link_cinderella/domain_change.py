"""Keep changes of citation destination independent of content preservation."""
from functools import lru_cache
from urllib.parse import urlsplit

import tldextract
from .x_posts import platform_redirect

# Bundled PSL only: no startup downloads and no dependence on network access.
_domains=tldextract.TLDExtract(suffix_list_urls=(),cache_dir=None,include_psl_private_domains=True)


@lru_cache(maxsize=8192)
def site_domain(url):
    parts=urlsplit(url)
    if parts.scheme not in {'http','https'} or not parts.hostname:
        return ''
    host=parts.hostname.rstrip('.').encode('idna').decode('ascii').lower()
    parsed=_domains(host)
    return parsed.top_domain_under_public_suffix or host.removeprefix('www.')


def refresh_domain_change(decision,references=()):
    original=decision['requested_url']
    browser=decision.get('browser') or {}
    final=decision.get('final_url','')
    via = 'short_link_html' if any(hop.get("kind") == "short_link_html" for hop in decision.get("history", [])) else 'http_redirect'
    if browser.get('main_status') and site_domain(browser.get('final_url','')):
        final=browser['final_url'];via='browser_navigation'
    first_domain,last_domain=site_domain(original),site_domain(final)
    changed=(first_domain and last_domain and first_domain!=last_domain and
             (decision.get('history') or (via=='browser_navigation' and browser.get('navigation'))))
    kind='destination_domain_changed'
    # Refresh derived data when a browser returns to the original domain.
    decision['findings']=[f for f in decision['findings'] if f['kind']!=kind]
    decision.pop('destination_change',None)
    if not changed or platform_redirect(original, final):
        return
    states=sorted({r.get('semantic',{}).get('state','not_established') for r in references})
    preserved=bool(states) and states==['preserved']
    label=('The link redirects to another domain. The cited material is available. The reason for the move is undetermined.'
           if preserved else 'The link redirects to another domain. The material status is assessed separately. The reason for the move is undetermined.')
    evidence={'from_url':original,'to_url':final,'from_domain':first_domain,'to_domain':last_domain,
              'via':via,'material_states':states,'reason_for_move':'not_established',
              'http_history':decision.get('history',[]),'browser_navigation':browser.get('navigation',[])}
    decision['destination_change']=evidence
    decision['findings'].append({'kind':kind,'severity':'warning','summary':label,'evidence':evidence})
