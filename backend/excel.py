"""Excel presentation only: all production totals and authorization come from services."""
from datetime import datetime, timezone
from io import BytesIO
import math
from uuid import UUID
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.utils import get_column_letter

MIME = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
DATE_FORMAT = 'yyyy-mm-dd hh:mm:ss'


def timestamp(value):
    if value is None:return None
    if isinstance(value,str):
        try:value=datetime.fromisoformat(value.replace('Z','+00:00'))
        except ValueError:return None
    if not isinstance(value,datetime) or value.utcoffset() is None:return None
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def put(cell,value):
    if isinstance(value,UUID):value=str(value)
    if isinstance(value,float) and not math.isfinite(value):value=None
    if value is None:value='—'
    if isinstance(value,str):
        # OOXML string cells cannot execute Excel formulas, including =, +, -, @ payloads.
        cell.value=ILLEGAL_CHARACTERS_RE.sub('',value);cell.data_type='s'
    else:cell.value=value
    cell.font=Font(name='Calibri',size=11,color='203044')
    cell.alignment=Alignment(vertical='top',wrap_text=True)
    if isinstance(value,datetime):cell.number_format=DATE_FORMAT
    elif isinstance(value,(float,int)) and not isinstance(value,bool):cell.number_format='#,##0.###'


def table(wb,name,title,generated,headers,rows,widths,note):
    ws=wb.create_sheet(name);ws.sheet_view.showGridLines=False
    n=len(headers)
    for row,value in ((1,title),(2,'BLISTER PACK INSPECTION & SORTING SCADA SYSTEM'),
                      (3,'Generated (UTC): '+generated.astimezone(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')),(4,note)):
        ws.merge_cells(start_row=row,start_column=1,end_row=row,end_column=n)
        put(ws.cell(row,1),value)
    ws['A1'].font=Font(name='Calibri',size=16,bold=True,color='17364E');ws.row_dimensions[1].height=27
    ws.row_dimensions[2].height=22;ws.row_dimensions[3].height=22;ws.row_dimensions[4].height=42
    for col,(header,width) in enumerate(zip(headers,widths),1):
        cell=ws.cell(5,col);put(cell,header);cell.fill=PatternFill('solid',fgColor='17364E');cell.font=Font(name='Calibri',size=11,bold=True,color='FFFFFF')
        ws.column_dimensions[get_column_letter(col)].width=width
    ws.row_dimensions[5].height=32
    for row_index,values in enumerate(rows,6):
        height=22
        for col,value in enumerate(values,1):
            cell=ws.cell(row_index,col);put(cell,value)
            if row_index%2==0:cell.fill=PatternFill('solid',fgColor='F0F4F7')
            if isinstance(cell.value,str):
                lines=sum(max(1,math.ceil(len(line)/max(8,widths[col-1]-3))) for line in cell.value.splitlines())
                height=max(height,15*lines+6)
        ws.row_dimensions[row_index].height=min(409,height)
    if not rows:ws['A4']='No records in this scope. '+note;ws['A4'].alignment=Alignment(wrap_text=True,vertical='top')
    ws.freeze_panes='A6';ws.auto_filter.ref=f'A5:{get_column_letter(n)}{max(5,ws.max_row)}'
    ws.print_title_rows='1:5';ws.sheet_properties.pageSetUpPr.fitToPage=True
    ws.page_setup.orientation='landscape';ws.page_setup.paperSize=ws.PAPERSIZE_A4;ws.page_setup.fitToWidth=1;ws.page_setup.fitToHeight=0
    return ws


def new_book():
    wb=Workbook();wb.remove(wb.active);wb.properties.creator='Blister AI System';return wb


def save(wb):
    stream=BytesIO();wb.save(stream);return stream.getvalue()


def history_workbook(data):
    wb=new_book();r=data['machine_run'];v=data['summary'];now=data['generated_at']
    rows=[('Machine run',r['id']),('Collection run',r['collection_run_id']),('Source',r['source']),
          ('Status',r['status']),('Start (UTC)',timestamp(r['started_at'])),('End (UTC)',timestamp(r['ended_at'])),
          ('Duration (s)',r['duration_seconds']),('End reason',r['end_reason'])]
    rows.extend((label,v.get(key)) for label,key in [('Total','total_checked'),('OK','OK'),('NG','NG'),('ERROR','ERROR'),('TIMEOUT','TIMEOUT'),('Pending','pending_count'),('Sorted count','sorted_count'),('Sort mismatch','sort_mismatch')])
    rows.extend((label,v.get(key)/100 if v.get(key) is not None else None) for label,key in [('OK rate','OK_rate_percent'),('NG rate','NG_rate_percent')])
    rows.extend([('Products exported',len(data['products'])),('Telemetry samples exported',len(data['telemetry']))])
    note='Selected machine run; current database snapshot. Rates = OK or NG / (OK + NG). ACTIVE is not final; INTERRUPTED duration is unknown.'
    ws=table(wb,'Summary','Machine run report',now,['Field','Value'],rows,[34,110],note)
    for i,(label,_) in enumerate(rows,6):
        if label.endswith('rate'):ws.cell(i,2).number_format='0.00%'
    table(wb,'Products','Products — '+r['source'],now,
          ['Timestamp (UTC)','Product ID','Result','Defect','Sorted To','Inspection Time','Source'],
          [[timestamp(p.get('timestamp')),str(p['product_id']),p.get('result'),p.get('defect_type'),p.get('sorted_to'),p.get('inspection_time'),p.get('source')] for p in data['products']],
          [23,40,14,55,15,20,18],
          'All completed product results in selected run, newest first. Inspection time unit not verified; SIMULATION is not a machine benchmark.')
    table(wb,'Telemetry','Recorded telemetry — '+r['source'],now,
          ['Timestamp (UTC)','Source','Connected','Running','Servo Ready','Speed'],
          [[timestamp(p['timestamp']),p['source'],p.get('connected'),p.get('running'),p.get('servo_ready'),p.get('speed')] for p in data['telemetry']],
          [23,18,16,16,18,20],
          'Selected machine run only, oldest first. Speed unit not verified. Disconnected speed is unavailable; no inferred or live data.')
    return save(wb)


def events_workbook(data):
    wb=new_book();filters='; '.join(f'{key}={value}' for key,value in data['filters'].items() if value is not None) or 'All readable events'
    table(wb,'Events','Event history',data['generated_at'],
          ['Timestamp (UTC)','Category','Type','Message','Source','Actor','Machine Run','Collection Run'],
          [[timestamp(e.get('timestamp')),e.get('category'),e.get('event_type'),e.get('message'),e.get('source'),e.get('actor_name') or e.get('actor_id'),e.get('machine_run_id'),e.get('collection_run_id')] for e in data['items']],
          [23,16,32,65,18,28,40,40],
          'Newest first. Filters: '+filters+'. Metadata omitted; AUTH visibility follows authenticated role.')
    return save(wb)


def alarms_workbook(data):
    wb=new_book();scope=data['scope'] or {};note='Source: '+str(scope.get('source','UNKNOWN'))+'; Flow: '+str(scope.get('flow_id','—'))+'. ACK is not CLEAR. Times in UTC.'
    headers=['Severity','State','Alarm','Message','Source','Raised At (UTC)','Acknowledged At (UTC)','Acknowledged By','Cleared At (UTC)','Machine Run']
    for name,items in [('Active',data['active']),('History',data['history'])]:
        table(wb,name,'Alarm '+name,data['generated_at'],headers,
              [[a.get('severity'),a.get('state'),a.get('code'),a.get('description'),a.get('source'),timestamp(a.get('raised_at')),timestamp(a.get('acknowledged_at')),a.get('acknowledged_by'),timestamp(a.get('cleared_at')),a.get('machine_run_id')] for a in items],
              [16,32,28,60,18,23,23,40,23,40],note+(' All recorded active instances.' if name=='Active' else ' Cleared instances among latest 100 API instances; same scope as SCADA History panel.'))
    return save(wb)
