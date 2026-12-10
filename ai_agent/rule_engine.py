"""Deterministic evidence; these thresholds are simulation settings."""
def analyze_rules(context):
    warnings=[]
    v=context['vision_status']
    current=context.get('current_machine',{'status':'NO_DATA'})
    if current['status']!='FRESH':
        warnings.append('Mẫu máy không mới hoặc không khả dụng; không kết luận trạng thái hiện tại.')
    elif current['alarm_assessment']['status']!='ASSESSED':
        warnings.append('Chưa đủ dữ liệu để xác nhận alarm hiện tại; không coi lỗi đã hết.')
    else:
        for alarm in current['alarm_assessment']['alarms']:
            warnings.append(f"Cảnh báo đang lưu: {alarm['alarm_code']} ({alarm['severity']})")
    if v['total_checked']==0:
        warnings.append('Có vỉ đang chờ kết quả kiểm tra.' if v.get('pending_count', 0) else 'Chưa có vỉ trong phiên này.')
    completed=v['OK']+v['NG']
    if completed and v['NG']/completed>0.2:
        warnings.append('Tỷ lệ NG vượt ngưỡng mô phỏng 20%; chưa phải ngưỡng nghiệm thu máy thật.')
    if v.get('ERROR',0) or v.get('TIMEOUT',0):
        warnings.append('Có lượt kiểm tra lỗi/quá hạn; không tính chúng thành OK.')
    if v.get('sort_mismatch',0):
        warnings.append('Có xác nhận phân loại khác kết quả Vision.')
    return {'warnings':warnings,'level':context.get('assessment_level','UNKNOWN'),
            'recommendations':['Đối chiếu ảnh, ánh sáng và sự kiện máy trước khi kết luận nguyên nhân.'],
            'limitations':['Dữ liệu SIMULATION không chứng minh năng suất/độ chính xác thật.',
                           'LLM chỉ giải thích snapshot; không điều khiển PLC.']}
