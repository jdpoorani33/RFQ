"""Bounded local visual triage. Images never create standalone requirement citations."""
from io import BytesIO
from pathlib import Path
import os
import re
from typing import Literal

from pydantic import Field

from ai import Strict, setting
from parsers import IMAGES


class VisualReview(Strict):
    layout: Literal['text','table','diagram','mixed','unreadable']
    review: bool
    regions: list[Literal['top','middle','bottom','left','right','whole_page']] = Field(max_length=4)


class VisualTranscription(Strict):
    layout: Literal['text','table','diagram','mixed','unreadable']
    lines: list[str] = Field(default_factory=list, max_length=60)
    unreadable_regions: list[str] = Field(default_factory=list, max_length=12)
    notes: str = Field(default='', max_length=500)


def targets(doc,blocks):
    mode=os.getenv('RFP_VISUAL_REVIEW','auto').lower()
    extension=Path(doc.get('name','')).suffix.lower()
    if mode not in ('auto','always') or extension not in IMAGES|{'.pdf'} or not doc.get('sha256'): return []
    cap=setting('RFP_VISUAL_PAGES',1,0,5)
    weak={}; diagrams={}; pending_visual={}
    for block in blocks:
        metadata=block.get('meta',{}); confidence=metadata.get('ocr_confidence')
        if block.get('method')=='visual_pending' or metadata.get('needs_visual_extraction'):
            index=metadata.get('page') if extension=='.pdf' else metadata.get('frame')
            if index: pending_visual[index]=0
        if confidence is not None and confidence<62:
            index=metadata.get('page') if extension=='.pdf' else metadata.get('frame')
            if index: weak[index]=confidence
    for warning in doc.get('warnings',[]):
        m=re.match(r'Page (\d+):\s*(.*)',warning)
        if not m: continue
        page=int(m[1]); message=m[2].lower()
        if any(s in message for s in ('low-confidence','ocr failed','ocr returned no text','no readable text','tesseract ocr unavailable')): weak[page]=0
        elif 'raster/diagram' in message: diagrams[page]=100
    ranked=sorted(pending_visual, key=lambda n: n) + [n for n in sorted(weak,key=lambda n:(weak[n],n)) if n not in pending_visual]
    if mode=='always' and not ranked: ranked=sorted(diagrams) or [1]
    limit=max(cap, min(10, len(pending_visual))) if pending_visual else cap
    return [{'index':i,'locator':f'Page {i}' if extension=='.pdf' else f'Image frame {i}',
             **({'needs_transcription': True} if i in pending_visual else {})} for i in ranked[:limit]]


def render(name,raw,index):
    from PIL import Image, ImageOps
    if Path(name).suffix.lower()=='.pdf':
        import pymupdf
        with pymupdf.open(stream=raw,filetype='pdf') as doc:
            page=doc[index-1]; scale=1024/max(page.rect.width,page.rect.height)
            pix=page.get_pixmap(matrix=pymupdf.Matrix(scale,scale),alpha=False)
            return pix.tobytes('jpg',jpg_quality=86)
    with Image.open(BytesIO(raw)) as source:
        source.seek(index-1)
        frame=ImageOps.exif_transpose(source).convert('RGB'); frame.thumbnail((1024,1024))
        output=BytesIO(); frame.save(output,format='JPEG',quality=86)
        return output.getvalue()


def inspect(model,image):
    return model.generate(VisualReview,
        'Classify the image layout. Mark regions needing human reading for possible missed labels, rows, arrows or text. '
        'Return only layout, review true or false, and region labels. Never transcribe or infer requirements.',
        {'purpose':'visual evidence triage'},output=160,image=image).model_dump()


def transcribe_visual(model, image, locator):
    return model.generate(VisualTranscription,
        'Read only clearly legible text, table rows, numbers, units, and labels visible in this image. '
        'Output each distinct line or row in lines exactly as shown. '
        'Never guess blurry, cut-off, or uncertain technical values—list unclear areas in unreadable_regions instead.',
        {'purpose': 'multimodal visual document reading', 'locator': locator}, output=900, image=image).model_dump()
