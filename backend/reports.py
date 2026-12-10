"""Authenticated downloads; workbook bytes stay in memory, not in the repository."""
from datetime import datetime
from typing import Annotated
from uuid import UUID
from fastapi import APIRouter, Depends, HTTPException, Response
from backend.auth import require_user
from database.auth import Session
from database.reports import history_report, events_report, alarms_report, ReportTooLarge
from backend.excel import MIME, history_workbook, events_workbook, alarms_workbook

router=APIRouter(prefix='/exports',dependencies=[Depends(require_user)])


def download(kind,data,build,context=''):
    stamp=data['generated_at'].strftime('%Y%m%dT%H%M%SZ')
    filename=f'Blister_{kind}_{context+"_" if context else ""}{stamp}.xlsx'
    return Response(build(data),media_type=MIME,headers={'Content-Disposition':f'attachment; filename="{filename}"'})


def read_report(reader,*args,**kwargs):
    try:return reader(*args,**kwargs)
    except ReportTooLarge as exc:raise HTTPException(413,str(exc)) from exc
    except ValueError as exc:raise HTTPException(422,'Invalid report filters') from exc


@router.get('/history.xlsx')
def export_history(machine_run_id: UUID):
    data=read_report(history_report,machine_run_id)
    return download('History',data,history_workbook,str(machine_run_id))


@router.get('/events.xlsx')
def export_events(session: Annotated[Session,Depends(require_user)],
                  start: datetime | None=None,end: datetime | None=None,
                  category: str | None=None,event_type: str | None=None,source: str | None=None,
                  collection_run_id: UUID | None=None,machine_run_id: UUID | None=None):
    data=read_report(events_report,include_auth=session.role=='MANAGER',start=start,end=end,
                     category=category,event_type=event_type,source=source,
                     collection_run_id=collection_run_id,machine_run_id=machine_run_id)
    return download('Events',data,events_workbook)


@router.get('/alarms.xlsx')
def export_alarms(run_id: UUID | None=None):
    data=read_report(alarms_report,run_id)
    return download('Alarms',data,alarms_workbook)
