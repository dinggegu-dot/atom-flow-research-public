"""Word 段落、表格与插图的统一证据定位。"""
from ..domain import DocumentElement, EvidenceLocator


def element(rep,source,order,kind,text,*,payload=None,semantic='parsed',**locator):
    return DocumentElement(id=f'{rep}:e{order+1}',representation_id=rep,order=order,type=kind,content=text,
        locator=EvidenceLocator(snapshot_id=source.snapshot_id,media_type=source.media_type,**locator),
        structured_payload=payload,semantic_parse_status=semantic)
