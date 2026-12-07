"""Facts about a returned image, without OCR or guesses from its filename."""
import struct
from urllib.parse import urlsplit


def observe_image(response, decision):
    if response.status != 200 or response.error or response.truncated:
        return
    if not response.media_type.startswith('image/'):
        return
    media = {'media_type': response.media_type, 'bytes': len(response.body)}
    body = response.body
    if body.startswith(b'\x89PNG\r\n\x1a\n') and len(body)>=24 and body[12:16]==b'IHDR':
        media['width'], media['height'] = struct.unpack('>II', body[16:24])
    elif body[:6] in {b'GIF87a', b'GIF89a'} and len(body)>=10:
        media['width'], media['height'] = struct.unpack('<HH', body[6:10])
    decision['media_observation'] = media
    original=urlsplit(response.requested_url)
    suffix=original.path.rsplit('/',1)[-1].rsplit('.',1)
    page_like=len(suffix)==1 or suffix[-1].lower() in {'php','htm','html','aspx'}
    if response.history and page_like:
        decision['findings'].append({'kind':'page_redirected_to_image','severity':'warning',
            'summary':'The page URL redirects to an image. The cited material requires separate verification',
            'evidence':{'history':response.history,**media}})


def image_description(media):
    text=f"Received {media['media_type']} ({media['bytes']} bytes)."
    if media.get('width') and media.get('height'):
        text+=f" Image dimensions are {media['width']} × {media['height']} pixels."
    return text+' Image contents were not inspected.'
