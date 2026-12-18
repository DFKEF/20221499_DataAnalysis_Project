# 이적 전 기록으로 EPL 이적생의 첫 시즌을 얼마나 예측할 수 있을까?

- **작성자**: 20221499 신건호
- **과목**: AI데이터분석및실습 (21501755) Final Tutorial
- **GitHub Pages (웹 튜토리얼)**: https://dfkef.github.io/20221499_DataAnalysis_Project/

## 파일 구성

- `index.html`: 노트북을 정적 HTML로 내보낸 GitHub Pages 메인 페이지
- `epl_transfer_prediction_tutorial.ipynb`: 전체 분석·시각화·가설검정·회귀 모델링·Appendix 1~2 실행 노트북
- `epl_transfers_2016_2025_raw.csv`: 2016/17~2025/26 EPL 이적생 10개 시즌 데이터
- `epl_transfers_2026_raw.csv`: 2026/27 EPL 여름 이적생 및 2026-12-17 기준 중간 성적 데이터 (Appendix 1)
- `appendix2_top5_defenders_eligible_2026_1217.csv`: 2026-12-17 기준 유럽 5대리그 적격 수비수 후보 데이터 (Appendix 2)
- `collect_data.py`, `collect_2026_appendix.py`, `transfer_windows.csv`: API-Football v3 + Transfermarkt 공개 데이터셋 수집 스크립트 (참고용)
- `requirements.txt`: 실행 환경 패키지 목록 (`scikit-learn>=1.4` 필요)

## 로컬 재현 방법 (API 키 불필요)

저장소에 포함된 CSV 3종만으로 API 키 없이 모든 셀·표·그래프를 동일하게 재현할 수 있습니다.

```bash
pip install -r requirements.txt
jupyter notebook epl_transfer_prediction_tutorial.ipynb
```
