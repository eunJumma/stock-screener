"""
퀀트 수준 주식 스크리너 실행 스크립트
FinanceDataReader를 사용하여 정교한 조건으로 종목을 발굴합니다.

스크리너 목록:
    1. 박스권 횡보: 60거래일 이상 횡보 (ATR(60)×5, 적응적 터치, 거래량 5%↓)
    2. 박스권 돌파 (거래량 동반): 완전한 박스권 조건 + 돌파 + 2배 거래량 + 150일선 위
    3. 박스권 돌파 (거래량 무관): 완전한 박스권 조건 + 저항선 돌파 후 10일 이내
    4. 풀백: 돌파 후 저항선으로 되돌아온 종목
    5. 거래량 폭발: 당일 거래량 6배 이상
    6. 거래량 급감: 급등 후 거래량 고갈 종목
"""
import FinanceDataReader as fdr
import pandas as pd
import numpy as np
import json
import pickle
import sys
import logging
from datetime import datetime, timedelta
import os
import time
import threading
import joblib
from pathlib import Path

# sklearn 모델 사전 임포트 (pickle 역직렬화 시 순환 임포트 방지)
from sklearn.linear_model import Lasso, LogisticRegression
from sklearn.preprocessing import StandardScaler

# 로컬 실행: KRX_ID/KRX_PW/KRX_API_KEY 를 Desktop 마스터 .env 에서 로드 (CI 는 secrets → env)
if not os.getenv('KRX_ID'):
    try:
        sys.path.insert(0, str(Path.home() / 'Desktop'))
        from env_loader import load_env
        load_env()
    except ImportError:
        pass

from scripts import ohlcv_store

# 로깅 설정
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s'
)
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, asdict
from typing import Optional, Tuple, List, Dict, Any, Iterable
from tqdm import tqdm

# scipy.signal for vectorized pivot detection (optional, fallback to loop if not available)
try:
    from scipy.signal import argrelextrema
    SCIPY_AVAILABLE = True
except ImportError:
    SCIPY_AVAILABLE = False

# ============================================================================
# 데이터 캐시 (스레드 안전)
# ============================================================================
_DATA_CACHE: Dict[str, pd.DataFrame] = {}
_CACHE_LOCK = threading.Lock()  # 캐시 접근 동기화용 Lock
CACHE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), '.cache')
FORCE_DOWNLOAD = '--fresh' in sys.argv  # 날짜별 저장소를 지우고 전체 재수집
_STORE_DATES: List[str] = []  # main() 의 update_store() 결과 (사용 거래일 목록)

# ============================================================================
# 성능 최적화: 박스권 분석 결과 캐시 (스레드 안전)
# - is_box_range() 함수가 4개 스크리너에서 반복 호출되는 것을 방지
# - 동일한 (ticker, df_hash, period) 조합에 대해 결과 재사용
# ============================================================================
_BOX_RANGE_CACHE: Dict[str, Tuple[bool, Dict[str, Any]]] = {}
_BOX_RANGE_CACHE_LOCK = threading.Lock()

# ATR 계산 결과 캐시 (is_box_range와 calculate_actual_box_days에서 중복 계산 방지)
_ATR_CACHE: Dict[str, float] = {}
_ATR_CACHE_LOCK = threading.Lock()


@contextmanager
def cache_manager():
    """
    캐시 생명주기 관리를 위한 컨텍스트 매니저.
    사용 후 명시적으로 캐시를 정리하여 메모리 누수 방지.
    """
    global _DATA_CACHE
    try:
        yield _DATA_CACHE
    finally:
        clear_cache()


def clear_cache() -> None:
    """전역 캐시를 명시적으로 정리합니다."""
    global _DATA_CACHE, _BOX_RANGE_CACHE, _ATR_CACHE, _market_latest_date_cache
    with _CACHE_LOCK:
        _DATA_CACHE.clear()
    # 박스권 분석 결과 캐시 정리
    with _BOX_RANGE_CACHE_LOCK:
        _BOX_RANGE_CACHE.clear()
    # ATR 캐시 정리
    with _ATR_CACHE_LOCK:
        _ATR_CACHE.clear()
    # 시장 최신 거래일 캐시 정리 (_DATA_CACHE에 종속)
    _market_latest_date_cache = None
    import gc
    gc.collect()

# ============================================================================
# 상수 정의
# ============================================================================
# 스크립트 위치 기준 상대 경로 (로컬/GitHub Actions 모두 호환)
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_PATH = os.path.join(SCRIPT_DIR, 'data')

# 박스권 스크리너 설정
BOX_PERIOD = 60  # 박스권 판단 기간 (약 3개월, 전체 스크리너 공통)
MIN_MARKET_CAP = 1000  # 최소 시가총액 (억원)
MAX_BOX_RANGE_PERCENT = 25.0  # 최대 허용 변동폭 (%)
ATR_PERIOD = 60  # ATR 계산 기간 (박스 기간과 동일)
ATR_MULTIPLE_MAX = 6  # ATR 배수 최대
ATR_TOUCH_MULTIPLE = 1.5  # ATR 기반 터치 허용범위 배수 (지지선 참고용)
PIVOT_WINDOW = 5  # 피벗 포인트 검출 윈도우
MIN_TOUCHES = 2  # 최소 터치 횟수
RESISTANCE_TOLERANCE = 0.02   # 저항선 터치 허용 오차 (고정 2%)
RESISTANCE_MIN_GAP = 5  # 저항선 터치 최소 간격 (거래일)
MAX_SLOPE_PERCENT = 0.05  # 최대 일평균 기울기 (%)
VOLUME_DECREASE_THRESHOLD = 0.95  # 거래량 감소 임계값 (후반 < 전반 × 0.95, 5% 감소)
BREAKOUT_WINDOW = 11  # 돌파 확인 윈도우 (10거래일 이내 = 오늘 포함 11행)
BREAKOUT_FAIL_PCT = 3.0  # 돌파 후 종가가 돌파 기준선보다 이만큼(%) 아래로 내려오면 돌파 실패

# ============================================================================
# ML 모델 (박스권 돌파)
# ============================================================================
MODEL_DIR = Path(SCRIPT_DIR) / "ml" / "models"
_box_reg_model = None
_box_cls_model = None
_box_models_loaded = False
_kospi_data = None

# ============================================================================
# ML 모델 (52주 신고가)
# ============================================================================
_52w_regressor = None
_52w_classifier = None
_52w_scaler = None
_52w_models_loaded = False

# ============================================================================
# ML 모델 (52주 신고가 근접)
# ============================================================================
_near_high_regressor = None
_near_high_classifier = None
_near_high_scaler = None
_near_high_models_loaded = False

# 52주 신고가 근접 ML 피처 (13개)
FEATURES_NEAR_HIGH = [
    'gap_pct', 'resistance_tests', 'days_since_high',
    'momentum_5d', 'volume_ratio', 'volume_trend',
    'volatility_contraction', 'atr_pct',
    'ma_alignment', 'trend_strength',
    'rs_vs_market', 'market_return',
    'pct_from_52w_low'
]

# 52주 신고가 ML 피처 (14개)
FEATURES_52W = [
    'breakout_pct', 'volume_surge', 'close_strength',
    'base_length', 'volatility_contraction', 'volume_dry_up',
    'ma200_slope', 'pct_above_52w_low',
    'rs_vs_market', 'market_return',
    'ma20_deviation', 'liquidity',
    'days_since_ath', 'atr_ratio'
]

# ML 피처 입력 길이: 이벤트일까지 최근 N행 (학습 ml/build_events.py 와 같아야 한다).
# 캐시 길이(550~800행)에 따라 days_since_ath 등이 달라지는 것을 막고, 200일선 기울기에 필요한 220행을 보장한다.
FEATURE_HISTORY_ROWS = 500


def _feature_frame(ticker, df, idx):
    """ML 피처 계산용 (프레임, 인덱스): 전체 캐시에서 이벤트일까지 최근 FEATURE_HISTORY_ROWS 행."""
    d = df.index[idx]
    full = _DATA_CACHE.get(ticker)
    src = full if full is not None and d in full.index else df
    w = src.loc[:d].tail(FEATURE_HISTORY_ROWS)
    return w, len(w) - 1


def load_box_breakout_models():
    """박스권 돌파 ML 모델 로드"""
    global _box_reg_model, _box_cls_model, _box_models_loaded

    if _box_models_loaded:
        return True

    reg_path = MODEL_DIR / "box_breakout_regression_model.joblib"
    cls_path = MODEL_DIR / "box_breakout_classification_model.joblib"

    try:
        if reg_path.exists() and cls_path.exists():
            _box_reg_model = joblib.load(reg_path)
            _box_cls_model = joblib.load(cls_path)
            _box_models_loaded = True
            print("[ML] 박스권 돌파 모델 로드 완료")
            return True
        else:
            print("[ML] 박스권 돌파 모델 파일 없음")
            return False
    except Exception as e:
        print(f"[ML] 모델 로드 실패: {e}")
        return False


_KOSPI_LOCK = threading.Lock()

def load_kospi_data():
    """시장 대리 지수 생성 (_DATA_CACHE 종목 기반, KRX API 불필요)"""
    global _kospi_data, _DATA_CACHE
    with _KOSPI_LOCK:
        if _kospi_data is not None:
            return _kospi_data

    # _DATA_CACHE의 대형주 종목들로 등가중 시장 지수 계산
    try:
        close_list = []
        for df in _DATA_CACHE.values():
            if df is not None and len(df) >= 200:
                close_list.append(df['Close'])
        if len(close_list) >= 100:
            combined = pd.concat(close_list, axis=1)
            avg_returns = combined.pct_change().mean(axis=1).fillna(0)
            market_index = (1 + avg_returns).cumprod() * 1000
            _kospi_data = pd.DataFrame({'Close': market_index})
            print(f"[ML] 시장 대리 지수 생성: {len(_kospi_data)}일 ({len(close_list)}개 종목)")
            return _kospi_data
    except Exception:
        pass

    # FDR fallback
    try:
        end_date = datetime.now()
        start_date = end_date - timedelta(days=400)
        _kospi_data = fdr.DataReader('KS11', start_date.strftime('%Y-%m-%d'))
        print(f"[ML] KOSPI 지수 로드 완료 (FDR): {len(_kospi_data)}일")
        return _kospi_data
    except Exception as e:
        print(f"[ML] KOSPI 지수 로드 실패: {e}")
        return None


def load_52w_models():
    """52주 신고가 ML 모델 로드"""
    global _52w_regressor, _52w_classifier, _52w_scaler, _52w_models_loaded

    if _52w_models_loaded:
        return True

    model_dir = MODEL_DIR / "52w_high"
    reg_path = model_dir / "regressor.pkl"
    cls_path = model_dir / "classifier.pkl"
    scaler_path = model_dir / "scaler.pkl"

    try:
        if all(p.exists() for p in [reg_path, cls_path, scaler_path]):
            with open(reg_path, 'rb') as f:
                _52w_regressor = pickle.load(f)
            with open(cls_path, 'rb') as f:
                _52w_classifier = pickle.load(f)
            with open(scaler_path, 'rb') as f:
                _52w_scaler = pickle.load(f)
            _52w_models_loaded = True
            print("[ML] 52주 신고가 모델 로드 완료")
            return True
        else:
            print("[ML] 52주 신고가 모델 파일 없음")
            return False
    except Exception as e:
        print(f"[ML] 52주 신고가 모델 로드 실패: {e}")
        return False


_KR_COLS = {'Open': '시가', 'High': '고가', 'Low': '저가', 'Close': '종가', 'Volume': '거래량'}


def calculate_52w_features(df, breakout_idx):
    """
    52주 신고가 ML 피처 (14개) — 학습과 같은 함수(ml/src/collect_training_data.calculate_features)를 쓴다.
    예전에는 추론용으로 따로 구현해 ma200_slope 등의 단위(%) 와 base_length 등의 정의가
    학습과 달라 모델 입력이 학습 분포를 벗어났다.
    시장지수는 학습(KOSPI/KOSDAQ)과 달리 캐시 종목 등가중 대리지수를 쓴다 (KS11 조회 불가).
    """
    from ml.src.collect_training_data import calculate_features

    market = _kospi_data.rename(columns={'Close': '종가'}) if _kospi_data is not None else pd.DataFrame()
    try:
        return calculate_features(df.rename(columns=_KR_COLS), breakout_idx, 0, market, 'KOSPI')
    except Exception:
        return None


def predict_52w_ml_batch(features_list):
    """52주 신고가 ML 배치 예측 (최적화)"""
    global _52w_regressor, _52w_classifier, _52w_scaler

    if not _52w_models_loaded or _52w_regressor is None or not features_list:
        return [(None, None)] * len(features_list)

    try:
        # 배치로 피처 배열 생성
        X = np.array([[f.get(feat, 0) for feat in FEATURES_52W] for f in features_list])
        X_scaled = _52w_scaler.transform(X)

        # 배치 예측
        predicted_gains = _52w_regressor.predict(X_scaled)
        success_probas = _52w_classifier.predict_proba(X_scaled)[:, 1] * 100

        results = []
        for pg, sp in zip(predicted_gains, success_probas):
            results.append((float(pg), float(sp)))

        return results
    except Exception as e:
        print(f"[ML] 52주 신고가 배치 예측 실패: {e}")
        return [(None, None)] * len(features_list)


# ============================================================================
# ML 함수 (52주 신고가 근접)
# ============================================================================

def load_near_high_models():
    """52주 신고가 근접 ML 모델 로드"""
    global _near_high_regressor, _near_high_classifier, _near_high_scaler, _near_high_models_loaded

    if _near_high_models_loaded:
        return True

    model_dir = MODEL_DIR / "near_high_52w"
    reg_path = model_dir / "regressor.pkl"
    cls_path = model_dir / "classifier.pkl"
    scaler_path = model_dir / "scaler.pkl"

    try:
        if all(p.exists() for p in [reg_path, cls_path, scaler_path]):
            with open(reg_path, 'rb') as f:
                _near_high_regressor = pickle.load(f)
            with open(cls_path, 'rb') as f:
                _near_high_classifier = pickle.load(f)
            with open(scaler_path, 'rb') as f:
                _near_high_scaler = pickle.load(f)
            _near_high_models_loaded = True
            print("[ML] 52주 신고가 근접 모델 로드 완료")
            return True
        else:
            print("[ML] 52주 신고가 근접 모델 파일 없음")
            return False
    except Exception as e:
        print(f"[ML] 52주 신고가 근접 모델 로드 실패: {e}")
        return False


def calculate_near_high_features(df, event_idx, high_52w):
    """
    52주 신고가 근접 ML 피처 계산 (13개)

    학습 데이터(collect_near_high_data.py)와 동일한 로직.
    """
    global _kospi_data

    try:
        if event_idx < 220:
            return None

        close = df['Close']
        high = df['High']
        low = df['Low']
        volume = df['Volume']

        event_price = close.iloc[event_idx]
        if event_price <= 0:
            return None

        # 1. gap_pct: 괴리율
        gap_pct = (event_price / high_52w - 1) * 100

        # 2. resistance_tests: 최근 60일 중 고가 5% 이내 종가 일수 (벡터화)
        test_start = max(0, event_idx - 60)
        close_window = close.iloc[test_start:event_idx]
        d_gap = (high_52w - close_window) / high_52w * 100
        resistance_tests = int(((d_gap > 0) & (d_gap <= NEAR_HIGH_52W_THRESHOLD)).sum())

        # 3. days_since_high: 52주 고가 후 경과 거래일
        high_52w_window = high.iloc[max(0, event_idx - HIGH_52W_PERIOD):event_idx]
        high_52w_pos_rel = high_52w_window.values.argmax()
        high_52w_pos = max(0, event_idx - HIGH_52W_PERIOD) + high_52w_pos_rel
        days_since_high = event_idx - high_52w_pos

        # 4. momentum_5d: 5거래일 수익률
        if event_idx >= 5:
            momentum_5d = (event_price / close.iloc[event_idx - 5] - 1) * 100
        else:
            momentum_5d = 0

        # 5. volume_ratio: 당일 거래량 / 20일 평균
        if event_idx >= 21:
            avg_vol_20 = volume.iloc[event_idx - 20:event_idx].mean()
            volume_ratio = volume.iloc[event_idx] / avg_vol_20 if avg_vol_20 > 0 else 1
        else:
            volume_ratio = 1

        # 6. volume_trend: 5일 평균 / 20일 평균 거래량
        if event_idx >= 20:
            vol_5d = volume.iloc[event_idx - 4:event_idx + 1].mean()
            vol_20d = volume.iloc[event_idx - 19:event_idx + 1].mean()
            volume_trend = vol_5d / vol_20d if vol_20d > 0 else 1
        else:
            volume_trend = 1

        # 7. volatility_contraction: 10일 수익률std / 60일 수익률std
        if event_idx >= 61:
            returns = close.pct_change()
            std_10d = returns.iloc[event_idx - 9:event_idx + 1].std()
            std_60d = returns.iloc[event_idx - 59:event_idx + 1].std()
            volatility_contraction = std_10d / std_60d if std_60d > 0 else 1
        else:
            volatility_contraction = 1

        # 8. atr_pct: ATR(14) / 종가 × 100
        if event_idx >= 15:
            h = high.iloc[event_idx - 13:event_idx + 1].values
            l = low.iloc[event_idx - 13:event_idx + 1].values
            c_prev = close.iloc[event_idx - 14:event_idx].values

            tr1 = h - l
            tr2 = np.abs(h - c_prev)
            tr3 = np.abs(l - c_prev)
            tr = np.maximum(np.maximum(tr1, tr2), tr3)
            atr_14 = tr.mean()
            atr_pct = atr_14 / event_price * 100
        else:
            atr_pct = 0

        # 9. ma_alignment: 정배열 점수 (0~4)
        score = 0
        ma_vals = {}
        for period in [5, 20, 60, 120, 200]:
            if event_idx >= period:
                ma_vals[period] = close.iloc[event_idx - period + 1:event_idx + 1].mean()
            else:
                ma_vals[period] = None

        if ma_vals[5] and ma_vals[20] and ma_vals[5] > ma_vals[20]:
            score += 1
        if ma_vals[20] and ma_vals[60] and ma_vals[20] > ma_vals[60]:
            score += 1
        if ma_vals[60] and ma_vals[120] and ma_vals[60] > ma_vals[120]:
            score += 1
        if ma_vals[120] and ma_vals[200] and ma_vals[120] > ma_vals[200]:
            score += 1
        ma_alignment = score

        # 10. trend_strength: 60일선 기울기
        if event_idx >= 80:
            ma60_now = close.iloc[event_idx - 59:event_idx + 1].mean()
            ma60_20ago = close.iloc[event_idx - 79:event_idx - 19].mean()
            trend_strength = (ma60_now / ma60_20ago - 1) * 100 if ma60_20ago > 0 else 0
        else:
            trend_strength = 0

        # 11, 12. rs_vs_market, market_return
        rs_vs_market = 0
        market_return = 0

        if event_idx >= 20 and _kospi_data is not None and len(_kospi_data) > 0:
            stock_return_20d = (event_price / close.iloc[event_idx - 20] - 1) * 100
            try:
                current_date = df.index[event_idx]
                market_idx = _kospi_data.index.get_indexer([current_date], method='nearest')[0]
                if market_idx >= 20:
                    m_close = _kospi_data['Close']
                    market_return = (m_close.iloc[market_idx] / m_close.iloc[market_idx - 20] - 1) * 100
                    rs_vs_market = stock_return_20d - market_return
            except Exception:
                pass

        # 13. pct_from_52w_low
        low_52w = low.iloc[max(0, event_idx - HIGH_52W_PERIOD):event_idx + 1].min()
        pct_from_52w_low = (event_price / low_52w - 1) * 100 if low_52w > 0 else 0

        return {
            'gap_pct': gap_pct,
            'resistance_tests': resistance_tests,
            'days_since_high': days_since_high,
            'momentum_5d': momentum_5d,
            'volume_ratio': volume_ratio,
            'volume_trend': volume_trend,
            'volatility_contraction': volatility_contraction,
            'atr_pct': atr_pct,
            'ma_alignment': ma_alignment,
            'trend_strength': trend_strength,
            'rs_vs_market': rs_vs_market,
            'market_return': market_return,
            'pct_from_52w_low': pct_from_52w_low,
        }
    except Exception as e:
        return None


def predict_near_high_ml_batch(features_list):
    """52주 신고가 근접 ML 배치 예측"""
    global _near_high_regressor, _near_high_classifier, _near_high_scaler

    if not _near_high_models_loaded or _near_high_regressor is None or not features_list:
        return [(None, None)] * len(features_list)

    try:
        X = np.array([[f.get(feat, 0) for feat in FEATURES_NEAR_HIGH] for f in features_list])
        X_scaled = _near_high_scaler.transform(X)

        predicted_gains = _near_high_regressor.predict(X_scaled)
        breakout_probas = _near_high_classifier.predict_proba(X_scaled)[:, 1] * 100

        results = []
        for pg, bp in zip(predicted_gains, breakout_probas):
            results.append((float(pg), float(bp)))

        return results
    except Exception as e:
        print(f"[ML] 52주 신고가 근접 배치 예측 실패: {e}")
        return [(None, None)] * len(features_list)


def calculate_box_features(df, breakout_idx, resistance, support):
    """
    박스권 돌파 피처 계산 (15개)

    성능 최적화: 자주 사용되는 슬라이싱 결과를 지역 변수로 캐싱하여
    반복적인 데이터프레임 슬라이싱을 방지합니다.
    """
    try:
        close = df['Close']
        high = df['High']
        low = df['Low']
        volume = df['Volume']
        open_price = df['Open']

        breakout_close = close.iloc[breakout_idx]
        breakout_high = high.iloc[breakout_idx]
        breakout_low = low.iloc[breakout_idx]
        breakout_open = open_price.iloc[breakout_idx]

        features = {}

        # 1. box_range_pct
        features['box_range_pct'] = (resistance - support) / support * 100 if support > 0 else 0

        # 2. breakout_strength
        features['breakout_strength'] = (breakout_close / resistance - 1) * 100 if resistance > 0 else 0

        # 성능 최적화: 20일 구간 슬라이싱 결과 캐싱 (여러 피처에서 공통 사용)
        if breakout_idx >= 20:
            close_20d = close.iloc[breakout_idx - 20:breakout_idx]
            volume_20d = volume.iloc[breakout_idx - 20:breakout_idx]
        else:
            close_20d = None
            volume_20d = None

        # 3. volume_surge
        if volume_20d is not None:
            vol_20d_avg = volume_20d.mean()
            features['volume_surge'] = volume.iloc[breakout_idx] / vol_20d_avg if vol_20d_avg > 0 else 1.0
        else:
            features['volume_surge'] = 1.0

        # 4. volume_dry_up
        if breakout_idx >= 40:
            vol_recent = volume.iloc[breakout_idx - 10:breakout_idx].mean()
            vol_past = volume.iloc[breakout_idx - 40:breakout_idx - 10].mean()
            features['volume_dry_up'] = vol_recent / vol_past if vol_past > 0 else 1.0
        else:
            features['volume_dry_up'] = 1.0

        # 5. close_strength
        if breakout_high != breakout_low:
            features['close_strength'] = (breakout_close - breakout_low) / (breakout_high - breakout_low)
        else:
            features['close_strength'] = 0.5

        # 6. volatility_contraction
        if breakout_idx >= 60:
            # 성능 최적화: close_20d 재사용
            recent_close = close_20d if close_20d is not None else close.iloc[breakout_idx - 20:breakout_idx]
            past_close = close.iloc[breakout_idx - 60:breakout_idx - 20]
            recent_vol = recent_close.std() / recent_close.mean() if recent_close.mean() > 0 else 0
            past_vol = past_close.std() / past_close.mean() if past_close.mean() > 0 else 0
            features['volatility_contraction'] = recent_vol / past_vol if past_vol > 0 else 1.0
        else:
            features['volatility_contraction'] = 1.0

        # 7. ma20_deviation
        if close_20d is not None:
            ma20 = close_20d.mean()
            features['ma20_deviation'] = (breakout_close / ma20 - 1) * 100 if ma20 > 0 else 0
        else:
            features['ma20_deviation'] = 0

        # 8. breakout_gap
        if breakout_idx >= 1:
            prev_close = close.iloc[breakout_idx - 1]
            features['breakout_gap'] = (breakout_open / prev_close - 1) * 100 if prev_close > 0 else 0
        else:
            features['breakout_gap'] = 0

        # 9. ma200_slope
        if breakout_idx >= 220:
            ma200_now = close.iloc[breakout_idx - 200:breakout_idx].mean()
            ma200_20d_ago = close.iloc[breakout_idx - 220:breakout_idx - 20].mean()
            features['ma200_slope'] = (ma200_now / ma200_20d_ago - 1) * 100 if ma200_20d_ago > 0 else 0
        else:
            features['ma200_slope'] = 0

        # 성능 최적화: 52주 구간 슬라이싱 결과 캐싱 (pct_above_52w_low, days_since_ath에서 공통 사용)
        lookback_start = max(0, breakout_idx - 250)
        low_52w_slice = low.iloc[lookback_start:breakout_idx]
        high_52w_slice = high.iloc[lookback_start:breakout_idx]

        # 10. pct_above_52w_low
        low_52w = low_52w_slice.min()
        features['pct_above_52w_low'] = (breakout_close / low_52w - 1) * 100 if low_52w > 0 else 0

        # 11. days_since_ath
        try:
            high_52w_idx = high_52w_slice.idxmax()
            breakout_date = df.index[breakout_idx]
            features['days_since_ath'] = (breakout_date - high_52w_idx).days
        except Exception:
            features['days_since_ath'] = 0

        # 12. rs_vs_market, 13. market_return
        if _kospi_data is not None and close_20d is not None:
            try:
                breakout_date = df.index[breakout_idx]
                kospi_idx = _kospi_data.index.get_indexer([breakout_date], method='nearest')[0]
                if kospi_idx >= 20:
                    market_return = (_kospi_data['Close'].iloc[kospi_idx] /
                                   _kospi_data['Close'].iloc[kospi_idx - 20] - 1) * 100
                    # 성능 최적화: close_20d 재사용
                    stock_return = (breakout_close / close_20d.iloc[0] - 1) * 100
                    features['market_return'] = market_return
                    features['rs_vs_market'] = stock_return - market_return
                else:
                    features['market_return'] = 0
                    features['rs_vs_market'] = 0
            except Exception:
                features['market_return'] = 0
                features['rs_vs_market'] = 0
        else:
            features['market_return'] = 0
            features['rs_vs_market'] = 0

        # 14. atr_ratio (성능 최적화: 벡터화 연산으로 변경)
        if breakout_idx >= 15:
            h = high.iloc[breakout_idx - 14:breakout_idx].values
            l = low.iloc[breakout_idx - 14:breakout_idx].values
            c_prev = close.iloc[breakout_idx - 15:breakout_idx - 1].values

            # 벡터화된 True Range 계산
            tr1 = h - l
            tr2 = np.abs(h - c_prev)
            tr3 = np.abs(l - c_prev)
            tr = np.maximum(np.maximum(tr1, tr2), tr3)

            atr_14 = tr.mean()
            features['atr_ratio'] = atr_14 / breakout_close * 100 if breakout_close > 0 else 0
        else:
            features['atr_ratio'] = 0

        # 15. liquidity
        if breakout_idx >= 5:
            close_5d = close.iloc[breakout_idx - 5:breakout_idx]
            volume_5d = volume.iloc[breakout_idx - 5:breakout_idx]
            liquidity = (close_5d * volume_5d).mean()
            features['liquidity'] = np.log1p(liquidity)
        else:
            features['liquidity'] = 0

        return features
    except Exception as e:
        return None


def predict_box_breakout(features):
    """ML 모델로 박스권 돌파 예측 (단일)"""
    if not _box_models_loaded or _box_reg_model is None or _box_cls_model is None:
        return 0.0, 0.0, 0.0

    try:
        # 회귀 모델
        reg_features = _box_reg_model['features']
        X_reg = np.array([[features.get(f, 0) for f in reg_features]])
        X_reg_scaled = _box_reg_model['scaler'].transform(X_reg)
        predicted_gain = float(_box_reg_model['model'].predict(X_reg_scaled)[0])

        # 분류 모델
        cls_features = _box_cls_model['features']
        X_cls = np.array([[features.get(f, 0) for f in cls_features]])
        X_cls_scaled = _box_cls_model['scaler'].transform(X_cls)
        success_prob = float(_box_cls_model['model'].predict_proba(X_cls_scaled)[0][1] * 100)

        # AI 종합 점수
        gain_score = min(100, max(0, predicted_gain * 3))
        ai_score = float(success_prob * 0.7 + gain_score * 0.3)

        # NaN 체크
        if np.isnan(success_prob) or np.isnan(predicted_gain) or np.isnan(ai_score):
            return 0.0, 0.0, 0.0

        return success_prob, predicted_gain, ai_score
    except Exception as e:
        return 0.0, 0.0, 0.0


def predict_box_breakout_batch(features_list):
    """박스권 돌파 ML 배치 예측 (최적화)"""
    if not _box_models_loaded or _box_reg_model is None or _box_cls_model is None or not features_list:
        return [(0.0, 0.0, 0.0)] * len(features_list)

    try:
        reg_features = _box_reg_model['features']
        cls_features = _box_cls_model['features']

        # 배치로 피처 배열 생성
        X_reg = np.array([[f.get(feat, 0) for feat in reg_features] for f in features_list])
        X_cls = np.array([[f.get(feat, 0) for feat in cls_features] for f in features_list])

        # 배치 스케일링
        X_reg_scaled = _box_reg_model['scaler'].transform(X_reg)
        X_cls_scaled = _box_cls_model['scaler'].transform(X_cls)

        # 배치 예측
        predicted_gains = _box_reg_model['model'].predict(X_reg_scaled)
        success_probs = _box_cls_model['model'].predict_proba(X_cls_scaled)[:, 1] * 100

        results = []
        for pg, sp in zip(predicted_gains, success_probs):
            pg = float(pg)
            sp = float(sp)
            gain_score = min(100, max(0, pg * 3))
            ai = float(sp * 0.7 + gain_score * 0.3)
            if np.isnan(sp) or np.isnan(pg) or np.isnan(ai):
                results.append((0.0, 0.0, 0.0))
            else:
                results.append((sp, pg, ai))

        return results
    except Exception as e:
        print(f"[ML] 박스권 돌파 배치 예측 실패: {e}")
        return [(0.0, 0.0, 0.0)] * len(features_list)


# ============================================================================
# 유틸리티 함수
# ============================================================================

def quick_range_check(df: pd.DataFrame, period: int, max_range: float) -> bool:
    """종가 기준 빠른 변동폭 사전 필터. 통과 시 True 반환."""
    last_close = df['Close'].iloc[-period:]
    if last_close.min() <= 0:
        return False
    quick_range = (last_close.max() - last_close.min()) / last_close.min() * 100
    return quick_range <= max_range


def _generate_df_hash(df: pd.DataFrame) -> str:
    """
    데이터프레임의 고유 해시를 생성합니다.
    캐시 키 생성에 사용됩니다.

    성능 최적화: 전체 데이터 대신 첫/마지막 날짜와 길이만 사용
    """
    if df.empty:
        return "empty"
    try:
        first_date = str(df.index[0])
        last_date = str(df.index[-1])
        length = len(df)
        if 'Close' in df.columns:
            first_close = df['Close'].iloc[0]
            last_close = df['Close'].iloc[-1]
        else:
            first_close = last_close = 0
        return f"{first_date}_{last_date}_{length}_{first_close:.2f}_{last_close:.2f}"
    except Exception:
        return str(id(df))


def calculate_atr(df: pd.DataFrame, period: int = 60, use_cache: bool = True) -> float:
    """
    ATR(Average True Range)을 계산합니다.

    ATR은 변동성 지표로, 박스권 범위를 동적으로 설정하는 데 사용됩니다.
    저변동 종목은 좁은 박스, 고변동 종목은 넓은 박스를 허용합니다.

    Args:
        df: OHLCV 데이터프레임 (High, Low, Close 컬럼 필수)
        period: ATR 계산 기간 (기본 60일)
        use_cache: 캐시 사용 여부 (기본 True)

    Returns:
        ATR 값 (비율, 0.01 = 1%)

    Formula:
        True Range = max(고가-저가, |고가-전일종가|, |저가-전일종가|)
        ATR = 60일간 True Range의 평균 / 종가

    Example:
        >>> atr = calculate_atr(df, 60)
        >>> print(f"ATR: {atr*100:.2f}%")
    """
    if len(df) < period + 1:
        return 0.0

    # 캐시 키 생성 및 캐시 조회 (성능 최적화)
    if use_cache:
        cache_key = f"{_generate_df_hash(df)}_{period}"
        with _ATR_CACHE_LOCK:
            if cache_key in _ATR_CACHE:
                return _ATR_CACHE[cache_key]

    recent = df.tail(period + 1)

    high = recent['High'].values
    low = recent['Low'].values
    close = recent['Close'].values

    # True Range 벡터화 계산
    tr1 = high[1:] - low[1:]
    tr2 = np.abs(high[1:] - close[:-1])
    tr3 = np.abs(low[1:] - close[:-1])
    tr = np.maximum(np.maximum(tr1, tr2), tr3)

    current_close = close[-1]
    if current_close <= 0:
        return 0.0

    atr_value = float(np.mean(tr) / current_close)

    # 캐시에 저장 (성능 최적화)
    if use_cache:
        with _ATR_CACHE_LOCK:
            _ATR_CACHE[cache_key] = atr_value

    return atr_value


def find_pivot_lows(prices: np.ndarray, n: int = 5) -> List[Tuple[int, float]]:
    """
    로컬 저점(Pivot Low)을 찾습니다.

    피벗 저점은 앞뒤 n일보다 낮은 가격을 가진 날입니다.
    지지선 확인에 사용됩니다.

    Args:
        prices: 종가 배열
        n: 피벗 검출 윈도우 (앞뒤 n일, 기본 5일)

    Returns:
        [(인덱스, 가격), ...] 형태의 피벗 저점 리스트

    Example:
        >>> pivots = find_pivot_lows(close_prices, n=5)
        >>> print(f"저점 {len(pivots)}개 발견")
    """
    if len(prices) < 2 * n + 1:
        return []

    # scipy가 사용 가능하면 벡터화된 argrelextrema 사용 (약 3-5배 빠름)
    if SCIPY_AVAILABLE:
        # argrelextrema는 order=n으로 앞뒤 n개와 비교
        indices = argrelextrema(prices, np.less, order=n)[0]
        return [(int(i), float(prices[i])) for i in indices]

    # 폴백: 기존 Python 루프 방식
    pivots = []
    for i in range(n, len(prices) - n):
        window = prices[i-n:i+n+1]
        if prices[i] == np.min(window):
            pivots.append((i, prices[i]))
    return pivots


def find_pivot_highs(prices: np.ndarray, n: int = 5) -> List[Tuple[int, float]]:
    """
    로컬 고점(Pivot High)을 찾습니다.

    피벗 고점은 앞뒤 n일보다 높은 가격을 가진 날입니다.
    저항선 확인에 사용됩니다.

    Args:
        prices: 종가 배열
        n: 피벗 검출 윈도우 (앞뒤 n일, 기본 5일)

    Returns:
        [(인덱스, 가격), ...] 형태의 피벗 고점 리스트

    Example:
        >>> pivots = find_pivot_highs(close_prices, n=5)
        >>> print(f"고점 {len(pivots)}개 발견")
    """
    if len(prices) < 2 * n + 1:
        return []

    # scipy가 사용 가능하면 벡터화된 argrelextrema 사용 (약 3-5배 빠름)
    if SCIPY_AVAILABLE:
        # argrelextrema는 order=n으로 앞뒤 n개와 비교
        indices = argrelextrema(prices, np.greater, order=n)[0]
        return [(int(i), float(prices[i])) for i in indices]

    # 폴백: 기존 Python 루프 방식
    pivots = []
    for i in range(n, len(prices) - n):
        window = prices[i-n:i+n+1]
        if prices[i] == np.max(window):
            pivots.append((i, prices[i]))
    return pivots


def count_touches_near_level(pivots: List[Tuple[int, float]], level: float, tolerance: float = 0.03, min_gap: int = 0) -> int:
    """
    특정 레벨 근처의 피벗 포인트 개수를 셉니다.

    지지선/저항선 확인에 사용됩니다.
    level ± tolerance 범위 안에 있는 피벗 개수를 반환합니다.
    min_gap > 0이면 연속된 터치 간 최소 간격(거래일)을 적용하여
    같은 봉 클러스터를 별개의 터치로 오인하는 것을 방지합니다.

    Args:
        pivots: [(인덱스, 가격), ...] 형태의 피벗 리스트
        level: 기준 레벨 (가격)
        tolerance: 허용 오차 비율 (기본 3%)
        min_gap: 연속 터치 간 최소 간격 거래일 (기본 0 = 제한 없음)

    Returns:
        터치 횟수

    Example:
        >>> touches = count_touches_near_level(pivot_highs, resistance, 0.015, min_gap=5)
        >>> if touches >= 2:
        ...     print("저항선 확인됨")
    """
    if level <= 0 or not pivots:
        return 0

    lower_bound = level * (1 - tolerance)
    upper_bound = level * (1 + tolerance)

    # 허용 범위 내 피벗만 필터 (인덱스 오름차순 유지)
    valid = [(idx, price) for idx, price in pivots
             if lower_bound <= price <= upper_bound]

    if not valid:
        return 0

    if min_gap == 0:
        return len(valid)

    # 최소 간격 적용: 그리디로 이전 터치와 min_gap 이상 떨어진 것만 카운트
    count = 0
    last_idx = -min_gap - 1
    for idx, _ in valid:
        if idx - last_idx >= min_gap:
            count += 1
            last_idx = idx
    return count


def calculate_linear_slope(prices: np.ndarray) -> float:
    """
    선형회귀로 일평균 기울기를 계산합니다.

    가격의 추세를 판단하는 데 사용됩니다.
    기울기가 작으면 횡보, 크면 상승/하락 추세입니다.

    Args:
        prices: 종가 배열

    Returns:
        일평균 기울기 (% 단위)
        양수: 상승 추세
        음수: 하락 추세
        0 근처: 횡보

    Example:
        >>> slope = calculate_linear_slope(close_prices)
        >>> if abs(slope) <= 0.05:
        ...     print("횡보 중")
    """
    if len(prices) < 2:
        return 0.0

    n = len(prices)
    mean_price = np.mean(prices)
    if mean_price <= 0:
        return 0.0

    # NumPy 기반 선형회귀 (scipy보다 3-5배 빠름)
    x = np.arange(n)
    x_mean = (n - 1) / 2.0
    numerator = np.dot(x - x_mean, prices - mean_price)
    denominator = n * (n * n - 1) / 12.0

    slope = numerator / denominator
    slope_percent = (slope / mean_price) * 100

    return slope_percent


def check_volume_decrease(volumes: np.ndarray, period: int = 60, threshold: float = 0.9) -> Tuple[bool, float]:
    """
    거래량 감소 여부를 확인합니다.

    전반부 vs 후반부 평균 거래량을 비교합니다.
    후반부가 전반부 × threshold 미만이면 감소로 판단합니다.

    Args:
        volumes: 거래량 배열
        period: 분석 기간 (기본 60일)
        threshold: 감소 임계값 (기본 0.9 = 10% 이상 감소 필요)

    Returns:
        (감소 여부, 감소율 %)

    Example:
        >>> is_decreasing, rate = check_volume_decrease(volumes, 60, 0.9)
        >>> if is_decreasing:
        ...     print(f"거래량 {rate:.1f}% 감소")
    """
    if len(volumes) < period:
        return False, 0.0

    recent = volumes[-period:]
    half = period // 2

    first_half_avg = np.mean(recent[:half])
    second_half_avg = np.mean(recent[half:])

    if first_half_avg <= 0:
        return False, 0.0

    # 거래량 감소 확인: 후반부 < 전반부 × threshold
    is_decreasing = second_half_avg < first_half_avg * threshold
    decrease_rate = ((first_half_avg - second_half_avg) / first_half_avg) * 100

    return is_decreasing, decrease_rate


def calculate_actual_box_days(df: pd.DataFrame, box_high: float, box_low: float, min_period: int = 60, tolerance: float = 0.03) -> int:
    """
    실제 박스권 기간을 계산합니다.

    최근 min_period 일의 박스 범위를 기준으로 더 과거로 거슬러 올라가며
    종가가 박스 범위 내에 있는 동안의 총 기간을 계산합니다.

    Args:
        df: OHLCV 데이터프레임
        box_high: 박스 상단 가격
        box_low: 박스 하단 가격
        min_period: 최소 박스 기간 (기본 60일)
        tolerance: 박스 범위 확장 허용 오차 (ATR 기반)

    Returns:
        실제 박스권 기간 (일)
    """
    if len(df) < min_period:
        return min_period

    close_prices = df['Close'].values

    extended_high = box_high * (1 + tolerance)
    extended_low = box_low * (1 - tolerance)

    # 최근 min_period 일은 이미 박스권으로 확인됨
    total_days = min_period

    # 그 이전 날짜들을 역순으로 확인 (벡터화)
    prior = close_prices[:len(close_prices) - min_period][::-1]
    in_box = (prior >= extended_low) & (prior <= extended_high)
    if in_box.all():
        total_days += len(prior)
    elif in_box.any():
        total_days += int(np.argmin(in_box))
    # in_box가 전부 False면 추가 없음

    return total_days


def is_box_range(df: pd.DataFrame, period: int = 60, use_cache: bool = True) -> Tuple[bool, Dict[str, Any]]:
    """
    박스권 여부를 6가지 조건으로 판단합니다.

    조건:
        ① 데이터 검증: period일 데이터 온전함 (NaN 없음)
        ② 박스 기간: period 거래일 이상
        ③ 변동폭: 박스 범위 ≤ ATR(60) × 6 AND 박스 범위 ≤ 25%
        ④ 저항선 터치: 종가 기준 ±2% 범위, 5거래일+ 간격으로 2회 이상
        ⑤ 추세 필터: |선형회귀 기울기| ≤ 0.05% (일평균)
        ⑥ 거래량 감소: 후반부 평균 < 전반부 평균 × 0.95
        (저점 지지 터치는 참고용, 필수 조건 아님)

    Args:
        df: OHLCV 데이터프레임
        period: 박스 판단 기간 (기본 60일)
        use_cache: 캐시 사용 여부 (기본 True, 성능 최적화)

    Returns:
        (박스권 여부, 상세 데이터 딕셔너리)

    Example:
        >>> is_box, data = is_box_range(df, 60)
        >>> if is_box:
        ...     print(f"박스권 확인: {data['range_percent']:.2f}%")

    Note:
        성능 최적화: 동일한 데이터프레임과 기간에 대한 결과를 캐싱하여
        4개 박스권 스크리너에서 중복 계산을 방지합니다. (60-70% 시간 단축)
    """
    # 캐시 키 생성 및 캐시 조회 (성능 최적화: 4개 스크리너에서 중복 호출 방지)
    if use_cache:
        cache_key = f"{_generate_df_hash(df)}_{period}"
        with _BOX_RANGE_CACHE_LOCK:
            if cache_key in _BOX_RANGE_CACHE:
                # 캐시된 결과의 복사본 반환 (원본 변경 방지)
                cached_is_box, cached_data = _BOX_RANGE_CACHE[cache_key]
                return cached_is_box, cached_data.copy()

    result_data = {
        'is_box': False,
        'box_high': 0,
        'box_low': 0,
        'range_percent': 0,
        'atr': 0,
        'atr_multiple': 0,
        'support_touches': 0,
        'resistance_touches': 0,
        'slope_daily': 0,
        'volume_decrease_rate': 0,
        'actual_days': period,  # 실제 횡보 기간 (기본값: 분석 기간)
        'failed_reason': ''
    }

    # ① 데이터 검증
    if len(df) < period:
        result_data['failed_reason'] = 'data_insufficient'
        if use_cache:
            with _BOX_RANGE_CACHE_LOCK:
                _BOX_RANGE_CACHE[cache_key] = (False, result_data.copy())
        return False, result_data

    recent = df.tail(period).copy()

    if recent['Close'].isna().any():
        result_data['failed_reason'] = 'nan_exists'
        if use_cache:
            with _BOX_RANGE_CACHE_LOCK:
                _BOX_RANGE_CACHE[cache_key] = (False, result_data.copy())
        return False, result_data

    # 슬라이싱 결과를 지역 변수로 캐싱 (성능 최적화: 반복 슬라이싱 방지)
    close_prices = recent['Close'].values
    volumes = recent['Volume'].values

    # ② 박스 범위 계산
    box_high = float(np.max(close_prices))
    box_low = float(np.min(close_prices))

    if box_low <= 0:
        result_data['failed_reason'] = 'invalid_price'
        if use_cache:
            with _BOX_RANGE_CACHE_LOCK:
                _BOX_RANGE_CACHE[cache_key] = (False, result_data.copy())
        return False, result_data

    range_percent = (box_high - box_low) / box_low * 100

    result_data['box_high'] = int(box_high)
    result_data['box_low'] = int(box_low)
    result_data['range_percent'] = round(range_percent, 2)

    # ③ ATR 기반 변동폭 검사 (ATR(60) 사용 - 박스 기간 변동성 반영)
    # ATR 캐시 활용으로 중복 계산 방지
    atr = calculate_atr(df, ATR_PERIOD, use_cache=True)
    atr_multiple = range_percent / (atr * 100) if atr > 0 else 999.0

    result_data['atr'] = round(atr * 100, 2)  # % 단위
    result_data['atr_multiple'] = round(atr_multiple, 2)

    # 조건: 박스 범위 ≤ ATR(60) × 6 AND 박스 범위 ≤ 25%
    if range_percent > MAX_BOX_RANGE_PERCENT:
        result_data['failed_reason'] = 'range_too_wide'
        if use_cache:
            with _BOX_RANGE_CACHE_LOCK:
                _BOX_RANGE_CACHE[cache_key] = (False, result_data.copy())
        return False, result_data

    if atr_multiple > ATR_MULTIPLE_MAX:
        result_data['failed_reason'] = 'atr_multiple_exceeded'
        if use_cache:
            with _BOX_RANGE_CACHE_LOCK:
                _BOX_RANGE_CACHE[cache_key] = (False, result_data.copy())
        return False, result_data

    # 저점 지지 터치 (참고용, 필수 조건 아님 — ATR 기반 동적 허용범위)
    touch_tolerance = atr * ATR_TOUCH_MULTIPLE
    pivot_lows = find_pivot_lows(close_prices, PIVOT_WINDOW)
    support_touches = count_touches_near_level(pivot_lows, box_low, touch_tolerance)
    result_data['support_touches'] = support_touches

    # ④ 저항선 터치 확인 (종가 기준, 고정 2%, 5거래일+ 간격)
    pivot_highs = find_pivot_highs(close_prices, PIVOT_WINDOW)
    resistance_touches = count_touches_near_level(
        pivot_highs, box_high, RESISTANCE_TOLERANCE, min_gap=RESISTANCE_MIN_GAP
    )
    result_data['resistance_touches'] = resistance_touches

    if resistance_touches < MIN_TOUCHES:
        result_data['failed_reason'] = 'resistance_touches_insufficient'
        if use_cache:
            with _BOX_RANGE_CACHE_LOCK:
                _BOX_RANGE_CACHE[cache_key] = (False, result_data.copy())
        return False, result_data

    # ⑥ 추세 필터 (선형회귀)
    slope = calculate_linear_slope(close_prices)
    result_data['slope_daily'] = round(slope, 4)

    if abs(slope) > MAX_SLOPE_PERCENT:
        result_data['failed_reason'] = 'trending'
        if use_cache:
            with _BOX_RANGE_CACHE_LOCK:
                _BOX_RANGE_CACHE[cache_key] = (False, result_data.copy())
        return False, result_data

    # ⑦ 거래량 감소 확인 (후반부 < 전반부 × 0.95)
    is_vol_decreasing, vol_decrease_rate = check_volume_decrease(volumes, period, VOLUME_DECREASE_THRESHOLD)
    result_data['volume_decrease_rate'] = round(vol_decrease_rate, 2)

    if not is_vol_decreasing:
        result_data['failed_reason'] = 'volume_not_decreasing'
        if use_cache:
            with _BOX_RANGE_CACHE_LOCK:
                _BOX_RANGE_CACHE[cache_key] = (False, result_data.copy())
        return False, result_data

    # 모든 조건 통과
    result_data['is_box'] = True
    result_data['failed_reason'] = ''

    # 실제 횡보 기간 계산 (60일 이상일 수 있음)
    # ATR 값을 재사용하여 중복 계산 방지
    actual_days = calculate_actual_box_days(df, box_high, box_low, period, touch_tolerance)
    result_data['actual_days'] = actual_days

    # 결과를 캐시에 저장 (성능 최적화)
    if use_cache:
        with _BOX_RANGE_CACHE_LOCK:
            _BOX_RANGE_CACHE[cache_key] = (True, result_data.copy())

    return True, result_data


# ============================================================================
# 데이터 수집 함수
# ============================================================================

def get_stock_list() -> pd.DataFrame:
    """
    KOSPI + KOSDAQ 보통주 중 시가총액 1,000억 이상.
    날짜별 저장소 최신 거래일 파일의 시가총액·시장·종목명 사용 (FDR StockListing / KRX OTP 의존 제거).
    update_store() 이후에 호출해야 한다.

    Returns:
        DataFrame with columns: Code, Name, MarketCap(억원), Market
    """
    print("종목 리스트 조회 중... (날짜별 저장소)")
    stocks = ohlcv_store.stock_list(_STORE_DATES, MIN_MARKET_CAP)
    print(f"  보통주 + 시가총액 {MIN_MARKET_CAP}억 이상: {len(stocks)}개 종목")
    return stocks



_market_latest_date_cache: Optional[pd.Timestamp] = None


def get_market_latest_date() -> Optional[pd.Timestamp]:
    """
    시장 최신 거래일(_DATA_CACHE 내 마지막 인덱스 중 오늘 이전의 최대값).

    캐시 증분 업데이트 실패로 일부 종목의 데이터가 뒤처진 경우를 감지하기 위함.
    FDR에서 최신 데이터를 받은 종목의 날짜를 '시장 기준'으로 삼고, 이보다 오래된
    종목은 스크리너에서 제외한다. (미래 날짜 이상치는 방어)
    """
    global _market_latest_date_cache
    if _market_latest_date_cache is not None:
        return _market_latest_date_cache

    today = pd.Timestamp(datetime.now().date())
    latest = None
    with _CACHE_LOCK:
        for df in _DATA_CACHE.values():
            if df is not None and len(df) > 0:
                d = df.index[-1]
                if d <= today and (latest is None or d > latest):
                    latest = d

    _market_latest_date_cache = latest
    return latest


def reset_market_latest_date_cache() -> None:
    """캐시 재계산이 필요한 시점에 호출 (e.g. _DATA_CACHE 재로드 후)."""
    global _market_latest_date_cache
    _market_latest_date_cache = None


def get_ohlcv(ticker: str, days: int = 200) -> Optional[pd.DataFrame]:
    """
    종목의 OHLCV (preload_all_data 가 채운 _DATA_CACHE 에서만 조회, 없으면 None).

    Args:
        ticker: 종목코드
        days: 조회 기간 (거래일)
    """
    with _CACHE_LOCK:
        df = _DATA_CACHE.get(ticker)
    if df is None or len(df) == 0:
        return None
    return df.tail(days) if len(df) >= days else df



def _save_cache() -> None:
    """
    _DATA_CACHE 를 .cache/stock_data_{오늘}.pkl 로 내보낸다.
    run_screeners 자신은 읽지 않는다 — ma60w_quality.py / multi_factor.py 가 읽는 호환용 산출물.
    이전 날짜 pkl 은 삭제 (원본은 .cache/daily 저장소).
    """
    os.makedirs(CACHE_DIR, exist_ok=True)
    name = f"stock_data_{datetime.now().strftime('%Y-%m-%d')}.pkl"
    for f in os.listdir(CACHE_DIR):
        if f.startswith('stock_data_') and f.endswith('.pkl') and f != name:
            os.remove(os.path.join(CACHE_DIR, f))
    with _CACHE_LOCK:
        cache_copy = _DATA_CACHE.copy()
    path = os.path.join(CACHE_DIR, name)
    with open(path, 'wb') as f:
        pickle.dump(cache_copy, f, protocol=pickle.HIGHEST_PROTOCOL)
    print(f"  호환 캐시 저장: {os.path.getsize(path) / 1024 / 1024:.0f}MB ({name})")



# ============================================================================
# 병렬 스크리닝 설정 - CPU 코어 수 기반 동적 설정
# ============================================================================
import multiprocessing

# CPU 코어 수 기반 최적 스레드 수 계산
_CPU_COUNT = multiprocessing.cpu_count()

# 스크리너 간 병렬 처리: min(6, CPU코어수) - 최적화로 증가
PARALLEL_SCREENER_WORKERS = min(6, _CPU_COUNT)

# 종목별 병렬 처리: I/O 바운드 작업이므로 코어 수의 2~4배 적절
# 최대 48개로 증가하여 처리 속도 향상
PARALLEL_STOCK_WORKERS = min(48, max(16, _CPU_COUNT * 4))

# 총 최대 동시 스레드 수 제한 (메모리 보호) - 최적화로 증가
_MAX_TOTAL_THREADS = 96
if PARALLEL_SCREENER_WORKERS * PARALLEL_STOCK_WORKERS > _MAX_TOTAL_THREADS:
    PARALLEL_STOCK_WORKERS = _MAX_TOTAL_THREADS // PARALLEL_SCREENER_WORKERS

logging.info(f"CPU 코어: {_CPU_COUNT}개 | 스크리너 워커: {PARALLEL_SCREENER_WORKERS}개 | 종목 워커: {PARALLEL_STOCK_WORKERS}개")


def parallel_screen_stocks(
    stocks: pd.DataFrame,
    process_func,
    desc: str = "스크리닝",
    max_workers: int = PARALLEL_STOCK_WORKERS
) -> List[Dict]:
    """
    종목별 스크리닝을 병렬로 처리합니다.

    Args:
        stocks: 종목 DataFrame
        process_func: 단일 종목 처리 함수 (row -> Optional[Dict])
        desc: 진행바 설명
        max_workers: 병렬 스레드 수

    Returns:
        스크리닝 결과 리스트
    """
    results = []
    rows = [row for _, row in stocks.iterrows()]

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {executor.submit(process_func, row): row for row in rows}

        for future in tqdm(as_completed(futures), total=len(futures), desc=desc, leave=False):
            try:
                result = future.result()
                if result is not None:
                    results.append(result)
            except Exception as e:
                logging.warning(f"스크리닝 오류: {e}")

    return results


def preload_all_data(stocks: pd.DataFrame, extra_tickers: Iterable[str] = ()) -> None:
    """
    날짜별 저장소(scripts/ohlcv_store.py)에서 종목별 OHLCV 를 만들어 _DATA_CACHE 에 채운다.
    종목별 API 호출 없음 (수정주가도 저장소의 등락률로 계산). 저장소 최신화는 main() 의 update_store().
    """
    global _DATA_CACHE
    tickers = set(stocks['Code']) | {t for t in extra_tickers if t}
    t0 = time.time()
    frames = ohlcv_store.build_frames(_STORE_DATES, tickers)
    with _CACHE_LOCK:
        _DATA_CACHE = frames
    reset_market_latest_date_cache()
    print(f"[데이터] {len(frames)}/{len(tickers)}개 종목 구성 ({time.time() - t0:.1f}초)")
    _save_cache()



# ============================================================================
# 박스권 스크리너
# ============================================================================

def screen_box_range(stocks: pd.DataFrame) -> List[Dict]:
    """
    박스권 스크리너: 60거래일 이상 진짜 횡보 중인 종목 발굴

    6가지 조건을 모두 충족해야 합니다:
        ① 시가총액 1,000억 원 이상
        ② 60일 데이터 검증 (NaN 없음)
        ③ 변동폭 ≤ ATR(60) × 6 AND ≤ 25%
        ④ 저항선 터치 2회 이상 (종가 기준 ±2%, 5거래일+ 간격)
        ⑤ 추세 필터: |기울기| ≤ 0.05%
        ⑥ 거래량 감소: 후반 30일 < 전반 30일 × 0.95

    Args:
        stocks: 종목 리스트 DataFrame

    Returns:
        박스권 종목 리스트
    """
    print("\n[박스권 스크리너 시작]")
    print(f"전체 종목: {len(stocks)}개")

    results = []

    # 필터링 통계
    stats = {
        'total': len(stocks),
        'market_cap': 0,
        'data_valid': 0,
        'range_atr': 0,
        'resistance_touch': 0,
        'trend': 0,
        'volume': 0
    }

    start_time = time.time()

    for idx, row in stocks.iterrows():
        ticker = row.get('Code', row.get('Symbol', ''))
        name = row.get('Name', '')
        market_cap = row.get('MarketCap', 0)

        if not ticker:
            continue

        # ① 시가총액 필터
        if market_cap < MIN_MARKET_CAP:
            continue
        stats['market_cap'] += 1

        # 데이터 조회 (150일선 계산을 위해 더 긴 기간 필요)
        df = get_ohlcv(ticker, 200)
        if df is None or len(df) < BOX_PERIOD:
            continue
        stats['data_valid'] += 1

        # 박스권 판별
        is_box, box_data = is_box_range(df, BOX_PERIOD)

        # 통계 업데이트 (각 단계에서 해당 카운터만 증가)
        failed = box_data['failed_reason']
        if failed == '':
            pass
        elif failed in ['range_too_wide', 'atr_multiple_exceeded']:
            stats['range_atr'] += 1
            continue
        elif failed == 'resistance_touches_insufficient':
            stats['resistance_touch'] += 1
            continue
        elif failed == 'trending':
            stats['trend'] += 1
            continue
        elif failed == 'volume_not_decreasing':
            stats['volume'] += 1
            continue
        else:
            continue

        if not is_box:
            continue

        # 모든 조건 통과
        stats['range_atr'] += 1
        stats['resistance_touch'] += 1
        stats['trend'] += 1
        stats['volume'] += 1

        # 현재가 및 등락률
        close_prices = df['Close']
        current_price = int(close_prices.iloc[-1])
        prev_price = float(close_prices.iloc[-2]) if len(close_prices) > 1 else current_price
        change_rate = (current_price - prev_price) / prev_price * 100 if prev_price > 0 else 0

        # 150일선 계산
        ma150 = None
        above_ma150 = False
        if len(close_prices) >= 150:
            ma150 = int(close_prices.rolling(150).mean().iloc[-1])
            above_ma150 = bool(current_price > ma150)

        results.append({
            'ticker': ticker,
            'name': name,
            'price': current_price,
            'change_rate': round(change_rate, 2),
            'market_cap': int(market_cap),  # 시가총액 (억원)
            'box_high': box_data['box_high'],
            'box_low': box_data['box_low'],
            'range_percent': box_data['range_percent'],
            'atr': box_data['atr'],
            'atr_multiple': box_data['atr_multiple'],
            'support_touches': box_data['support_touches'],
            'resistance_touches': box_data['resistance_touches'],
            'slope_daily': box_data['slope_daily'],
            'volume_decrease_rate': box_data['volume_decrease_rate'],
            'days': box_data.get('actual_days', BOX_PERIOD),  # 실제 횡보 기간 사용
            'ma150': ma150,  # 150일 이동평균
            'above_ma150': above_ma150,  # 150일선 위 여부
            'updated_at': datetime.now().isoformat()
        })

    elapsed = time.time() - start_time

    # 변동폭이 작은 순으로 정렬
    results.sort(key=lambda x: x['range_percent'])

    # 통계 출력
    print(f"├─ 시총 {MIN_MARKET_CAP}억+ 필터: {stats['total']} → {stats['market_cap']}개")
    print(f"├─ 데이터 검증: {stats['market_cap']} → {stats['data_valid']}개")
    print(f"├─ 변동폭(ATR) 필터: {stats['data_valid']} → {stats['range_atr']}개")
    print(f"├─ 저항선 터치 필터: {stats['range_atr']} → {stats['resistance_touch']}개")
    print(f"├─ 추세 필터: {stats['resistance_touch']} → {stats['trend']}개")
    print(f"└─ 거래량 감소 필터: {stats['trend']} → {stats['volume']}개")
    print(f"[완료] 박스권 종목: {len(results)}개 (소요시간: {elapsed:.1f}초)")

    return results


# ============================================================================
# 박스권 돌파 스크리너 (거래량 동반)
# ============================================================================

def screen_box_breakout(stocks: pd.DataFrame) -> List[Dict]:
    """
    박스권 돌파 스크리너 (거래량 동반)

    조건:
        - 사전 조건: 수정된 박스권 조건 만족 (이전에 박스권이었던 종목)
        - 저항선: 박스 상단
        - 돌파 조건: 당일 종가 > 저항선 × 1.015
        - 거래량 조건: 당일 거래량 ≥ 20일 평균 × 2배
        - 이평선 조건: 150일선 위

    Args:
        stocks: 종목 리스트 DataFrame

    Returns:
        돌파 종목 리스트
    """
    print("\n[박스권 돌파 (거래량 동반) 스크리너 시작]")

    # ML 모델 및 KOSPI 데이터 로드
    load_box_breakout_models()
    if _kospi_data is None:
        load_kospi_data()

    results = []

    stats = {'total': len(stocks), 'box_history': 0, 'breakout': 0, 'volume': 0, 'ma150': 0}

    for idx, row in stocks.iterrows():
        ticker = row.get('Code', row.get('Symbol', ''))
        name = row.get('Name', '')
        market_cap = row.get('MarketCap', 0)

        if not ticker:
            continue

        df = get_ohlcv(ticker, 200)
        if df is None or len(df) < 160:
            continue

        # 박스권 + 돌파 확인 (합집합 방식)
        breakout_day = None
        breakout_idx = None
        box_high = None
        box_low = None

        for box_end in range(BREAKOUT_WINDOW, 0, -1):
            box_start = BOX_PERIOD * 2 + box_end
            if len(df) < box_start:
                continue
            box_period_df = df.iloc[-box_start:-box_end]
            if len(box_period_df) < BOX_PERIOD + 1:
                continue

            # 빠른 사전 필터
            if not quick_range_check(box_period_df, BOX_PERIOD, MAX_BOX_RANGE_PERCENT):
                continue

            is_box, box_data = is_box_range(box_period_df, BOX_PERIOD)
            if not is_box:
                continue

            candidate_days = df.iloc[-box_end:]
            for i, (date, row_data) in enumerate(candidate_days.iterrows()):
                if row_data['Close'] > box_data['box_high'] * 1.015:
                    breakout_day = date
                    breakout_idx = df.index.get_loc(date)
                    box_high = box_data['box_high']
                    box_low = box_data['box_low']
                    break
            if breakout_day is not None:
                break

        if breakout_day is None:
            continue

        stats['box_history'] += 1
        stats['breakout'] += 1

        # 거래량 조건: 돌파일 거래량 ≥ 20일 평균 × 2배
        if breakout_idx < 20:
            continue

        avg_volume = df['Volume'].iloc[breakout_idx-20:breakout_idx].mean()
        breakout_volume = df['Volume'].iloc[breakout_idx]

        if avg_volume <= 0:
            continue

        volume_ratio = breakout_volume / avg_volume
        if volume_ratio < 2:
            continue

        stats['volume'] += 1

        # 150일선 조건
        ma150 = df['Close'].rolling(150).mean()
        if pd.isna(ma150.iloc[-1]):
            continue

        current_price = df['Close'].iloc[-1]
        if current_price <= ma150.iloc[-1]:
            continue

        stats['ma150'] += 1

        # 등락률
        prev_price = float(df['Close'].iloc[-2])
        change_rate = (current_price - prev_price) / prev_price * 100 if prev_price > 0 else 0

        # 돌파 실패: 이미 박스 상단 −3% 아래로 되돌아왔으면 제외 (보존 종목과 같은 기준)
        if current_price < box_high * (1 - BREAKOUT_FAIL_PCT / 100):
            continue

        # 저항선 대비 상승률
        breakout_pct = (current_price - box_high) / box_high * 100

        # 돌파일 종가 기준 등락률
        breakout_close = float(df['Close'].iloc[breakout_idx]) if breakout_idx is not None else box_high
        gain_since_breakout = (current_price - breakout_close) / breakout_close * 100 if breakout_close > 0 else 0

        # ML 피처 계산 (배치 예측용)
        features = None
        if _box_models_loaded:
            features = calculate_box_features(*_feature_frame(ticker, df, breakout_idx), box_high, box_low)

        days_since_breakout = len(df) - 1 - breakout_idx

        results.append({
            'ticker': ticker,
            'name': name,
            'price': int(current_price),
            'change_rate': round(change_rate, 2),
            'breakout_date': breakout_day.strftime('%Y-%m-%d'),
            'days_since_breakout': days_since_breakout,
            'breakout_price': int(box_high),
            'breakout_pct': round(breakout_pct, 2),
            'gain_since_breakout': round(gain_since_breakout, 2),
            'volume_ratio': round(volume_ratio, 1),
            'ma150': int(ma150.iloc[-1]),
            'above_ma150': bool(current_price > ma150.iloc[-1]),
            'market_cap': int(market_cap),
            'success_prob': 0.0,
            'predicted_gain': 0.0,
            'ai_score': 0.0,
            'updated_at': datetime.now().isoformat(),
            '_features': features  # 임시 저장
        })

    # --- ML 배치 예측 (최적화) ---
    if _box_models_loaded and results:
        features_list = [r['_features'] for r in results if r['_features'] is not None]
        valid_indices = [i for i, r in enumerate(results) if r['_features'] is not None]

        if features_list:
            predictions = predict_box_breakout_batch(features_list)
            for idx, (sp, pg, ai) in zip(valid_indices, predictions):
                results[idx]['success_prob'] = round(sp, 1)
                results[idx]['predicted_gain'] = round(pg, 1)
                results[idx]['ai_score'] = round(ai, 1)

    # 임시 피처 필드 제거
    for r in results:
        r.pop('_features', None)

    # --- 기존 등록 종목 유지 (10거래일 이내) ---
    results = _preserve_prev_results(
        'box_breakout.json', results, BREAKOUT_WINDOW - 1,
        ref_date_key='breakout_date', days_since_key='days_since_breakout', stocks=stocks,
        invalidate=_failed_breakout('breakout_price'),
    )

    # AI 점수 높은 순 정렬 (모델 있으면), 없으면 거래량
    if _box_models_loaded:
        results.sort(key=lambda x: x['ai_score'], reverse=True)
    else:
        results.sort(key=lambda x: x.get('volume_ratio', 0), reverse=True)

    print(f"├─ 박스권 이력: {stats['total']} → {stats['box_history']}개")
    print(f"├─ 돌파 확인: {stats['box_history']} → {stats['breakout']}개")
    print(f"├─ 거래량 2배+: {stats['breakout']} → {stats['volume']}개")
    print(f"└─ 150일선 위: {stats['volume']} → {stats['ma150']}개")
    print(f"[완료] 박스권 돌파 종목: {len(results)}개")

    return results


# ============================================================================
# 박스권 돌파 스크리너 (거래량 무관)
# ============================================================================

def screen_box_breakout_simple(stocks: pd.DataFrame) -> List[Dict]:
    """
    박스권 돌파 스크리너 (거래량 무관) + ML 예측

    조건:
        - 사전 조건: 박스권 전체 조건 만족 (60일 기간)
        - 저항선: 박스 상단
        - 돌파 조건: 종가 > 저항선 × 1.015 (상단 +1.5% 초과)
        - 경과 기간: 돌파일로부터 10 거래일 이내
        - 거래량/이평선 조건: 없음

    ML 예측:
        - 성공확률: XGBoost 분류 모델 (15개 피처)
        - 예상수익률: Ridge 회귀 모델 (10개 피처)
        - AI점수: 성공확률 × 0.7 + 수익률점수 × 0.3

    Args:
        stocks: 종목 리스트 DataFrame

    Returns:
        돌파 종목 리스트 (AI점수 내림차순 정렬)
    """
    print("\n[박스권 돌파 (거래량 무관) 스크리너 시작]")

    # ML 모델 로드
    load_box_breakout_models()

    results = []

    for idx, row in stocks.iterrows():
        ticker = row.get('Code', row.get('Symbol', ''))
        name = row.get('Name', '')
        market_cap = row.get('MarketCap', 0)

        if not ticker:
            continue

        df = get_ohlcv(ticker, 200)
        if df is None or len(df) < BOX_PERIOD * 2 + BREAKOUT_WINDOW:
            continue

        # 박스권 + 돌파 확인 (합집합 방식)
        breakout_day = None
        days_since = 0
        resistance = None
        support = None
        breakout_idx = None

        for box_end in range(BREAKOUT_WINDOW, 0, -1):
            box_start = BOX_PERIOD * 2 + box_end
            if len(df) < box_start:
                continue
            box_period_df = df.iloc[-box_start:-box_end]
            if len(box_period_df) < BOX_PERIOD + 1:
                continue

            # 빠른 사전 필터
            if not quick_range_check(box_period_df, BOX_PERIOD, MAX_BOX_RANGE_PERCENT):
                continue

            is_box, box_data = is_box_range(box_period_df, BOX_PERIOD)
            if not is_box:
                continue

            candidate_days = df.iloc[-box_end:]
            for i, (date, row_data) in enumerate(candidate_days.iterrows()):
                if row_data['Close'] > box_data['box_high'] * 1.015:
                    breakout_day = date
                    days_since = len(candidate_days) - i - 1
                    resistance = box_data['box_high']
                    support = box_data['box_low']
                    # 돌파 인덱스 계산
                    breakout_idx = len(df) - box_end + i
                    break
            if breakout_day is not None:
                break

        if breakout_day is None:
            continue

        current_price = df['Close'].iloc[-1]
        prev_price = float(df['Close'].iloc[-2])
        change_rate = (current_price - prev_price) / prev_price * 100 if prev_price > 0 else 0

        # 저항선 대비 상승률
        breakout_pct = (current_price - resistance) / resistance * 100

        # 돌파일 종가 기준 등락률
        breakout_close = float(df['Close'].iloc[breakout_idx]) if breakout_idx is not None else resistance
        gain_since_breakout = (current_price - breakout_close) / breakout_close * 100 if breakout_close > 0 else 0

        # 돌파 실패: 이미 저항선 −3% 아래로 되돌아왔으면 제외 (보존 종목과 같은 기준)
        if current_price < resistance * (1 - BREAKOUT_FAIL_PCT / 100):
            continue

        # 150일선 계산
        ma150 = None
        above_ma150 = False
        if len(df) >= 150:
            ma150 = int(df['Close'].rolling(150).mean().iloc[-1])
            above_ma150 = bool(current_price > ma150)

        # ML 피처 계산 (배치 예측용)
        features = None
        if _box_models_loaded and breakout_idx is not None and support is not None:
            features = calculate_box_features(*_feature_frame(ticker, df, breakout_idx), resistance, support)

        results.append({
            'ticker': ticker,
            'name': name,
            'price': int(current_price),
            'change_rate': round(change_rate, 2),
            'breakout_date': breakout_day.strftime('%Y-%m-%d'),
            'resistance': int(resistance),
            'days_since_breakout': days_since,
            'breakout_pct': round(breakout_pct, 2),
            'gain_since_breakout': round(gain_since_breakout, 2),
            'ma150': ma150,
            'above_ma150': above_ma150,
            'market_cap': int(market_cap),
            'success_prob': 0.0,
            'predicted_gain': 0.0,
            'ai_score': 0.0,
            'updated_at': datetime.now().isoformat(),
            '_features': features  # 임시 저장
        })

    # --- ML 배치 예측 (최적화) ---
    if _box_models_loaded and results:
        features_list = [r['_features'] for r in results if r['_features'] is not None]
        valid_indices = [i for i, r in enumerate(results) if r['_features'] is not None]

        if features_list:
            predictions = predict_box_breakout_batch(features_list)
            for idx, (sp, pg, ai) in zip(valid_indices, predictions):
                results[idx]['success_prob'] = round(sp, 1)
                results[idx]['predicted_gain'] = round(pg, 1)
                results[idx]['ai_score'] = round(ai, 1)

    # 임시 피처 필드 제거
    for r in results:
        r.pop('_features', None)

    # --- 기존 등록 종목 유지 (10거래일 이내) ---
    results = _preserve_prev_results(
        'box_breakout_simple.json', results, BREAKOUT_WINDOW - 1,
        ref_date_key='breakout_date', days_since_key='days_since_breakout', stocks=stocks,
        invalidate=_failed_breakout('resistance'),
    )

    # ML 모델 있으면 AI점수 내림차순, 없으면 최근 돌파 순 정렬
    if _box_models_loaded:
        results.sort(key=lambda x: x['ai_score'], reverse=True)
    else:
        results.sort(key=lambda x: x['days_since_breakout'])

    print(f"[완료] 박스권 돌파 (무관) 종목: {len(results)}개")

    return results


# ============================================================================
# 풀백 스크리너
# ============================================================================

# 풀백 설정
PULLBACK_LOOKBACK = 20         # 돌파 탐색 기간 (거래일)
PULLBACK_MIN_DAYS = 3          # 풀백 최소 경과일
PULLBACK_TOLERANCE = 0.05      # 풀백 허용범위 (±5%)
PULLBACK_VOLUME_DECREASE = 50  # 거래량 감소 임계값 (%)
PULLBACK_RECENT_DAYS = 5       # 최근 거래량 평균 기간

def screen_pullback(stocks: pd.DataFrame) -> List[Dict]:
    """
    풀백 스크리너: 돌파 후 저항선으로 되돌아온 종목

    조건:
        - 사전 조건: 박스권 돌파 (거래량 동반) 조건 충족한 돌파 발생 이력
        - 풀백 기간: 돌파 후 10 거래일 이내
        - 풀백 조건: 현재 주가가 저항선 ± 5% 영역으로 되돌아옴
        - 거래량 조건: 풀백 구간 평균 거래량 < 돌파일 거래량 × 50%
        - 이평선 조건: 150일선 위 유지

    Args:
        stocks: 종목 리스트 DataFrame

    Returns:
        풀백 종목 리스트
    """
    print("\n[풀백 스크리너 시작]")
    results = []

    for idx, row in stocks.iterrows():
        ticker = row.get('Code', row.get('Symbol', ''))
        name = row.get('Name', '')
        market_cap = row.get('MarketCap', 0)

        if not ticker:
            continue

        df = get_ohlcv(ticker, 200)
        if df is None or len(df) < 160:
            continue

        # 박스권 구간 확인 (140~20일 전 데이터, 마지막 60일을 박스로 분석)
        box_period_df = df.iloc[-(BOX_PERIOD*2+20):-20].copy()
        if len(box_period_df) < BOX_PERIOD + 1:
            continue

        # 박스권이었는지 체크 (전체 조건 적용)
        is_box, box_data = is_box_range(box_period_df, BOX_PERIOD)
        if not is_box:
            continue

        resistance = box_data['box_high']

        # 돌파 기간 내 거래량 2배 이상이었는지 확인
        breakout_period = df.iloc[-PULLBACK_LOOKBACK:-PULLBACK_MIN_DAYS]
        breakout_day = None
        breakout_idx = None
        breakout_volume = 0

        for i, (date, row_data) in enumerate(breakout_period.iterrows()):
            idx_in_df = df.index.get_loc(date)
            if idx_in_df < 20:
                continue

            # 돌파 조건
            if row_data['Close'] > resistance * 1.015:
                # 거래량 조건
                avg_vol = df['Volume'].iloc[idx_in_df-20:idx_in_df].mean()
                if avg_vol > 0 and row_data['Volume'] >= avg_vol * 2:
                    breakout_day = date
                    breakout_idx = idx_in_df
                    breakout_volume = row_data['Volume']
                    break

        if breakout_day is None:
            continue

        # 150일선 조건
        ma150 = df['Close'].rolling(150).mean()
        if pd.isna(ma150.iloc[-1]):
            continue

        current_price = float(df['Close'].iloc[-1])
        if current_price <= ma150.iloc[-1]:
            continue

        # 풀백 조건: 현재가가 저항선 허용범위 이내
        pullback_lower = resistance * (1 - PULLBACK_TOLERANCE)
        pullback_upper = resistance * (1 + PULLBACK_TOLERANCE)

        if not (pullback_lower <= current_price <= pullback_upper):
            continue

        # 거래량 감소 조건
        recent_avg_volume = df['Volume'].iloc[-PULLBACK_RECENT_DAYS:].mean()
        if breakout_volume > 0:
            volume_decrease = (1 - recent_avg_volume / breakout_volume) * 100
            if volume_decrease < PULLBACK_VOLUME_DECREASE:
                continue
        else:
            continue

        prev_price = float(df['Close'].iloc[-2])
        change_rate = (current_price - prev_price) / prev_price * 100 if prev_price > 0 else 0

        pullback_ratio = abs((current_price - resistance) / resistance * 100)

        results.append({
            'ticker': ticker,
            'name': name,
            'price': int(current_price),
            'change_rate': round(change_rate, 2),
            'breakout_date': breakout_day.strftime('%Y-%m-%d'),
            'resistance': int(resistance),
            'pullback_ratio': round(pullback_ratio, 2),
            'volume_decrease': int(volume_decrease),
            'ma150': int(ma150.iloc[-1]),
            'above_ma150': bool(current_price > ma150.iloc[-1]),
            'market_cap': int(market_cap),
            'updated_at': datetime.now().isoformat()
        })

    # 풀백 비율이 작은 순 정렬 (저항선에 가까울수록 좋음)
    results.sort(key=lambda x: x['pullback_ratio'])

    print(f"[완료] 풀백 종목: {len(results)}개")

    return results


# ============================================================================
# 거래량 폭발 스크리너
# ============================================================================

def screen_volume_explosion(stocks: pd.DataFrame) -> List[Dict]:
    """
    거래량 폭발 스크리너: 당일 거래량이 40일 평균의 6배 이상 + 6% 이상 장대양봉

    Args:
        stocks: 종목 리스트 DataFrame

    Returns:
        거래량 폭발 종목 리스트
    """
    print("\n[거래량 폭발 스크리너 시작]")
    results = []

    for idx, row in stocks.iterrows():
        ticker = row.get('Code', row.get('Symbol', ''))
        name = row.get('Name', '')
        market_cap = row.get('MarketCap', 0)

        if not ticker:
            continue

        df = get_ohlcv(ticker, 200)  # 150일선 계산을 위해 200일 필요
        if df is None or len(df) < 41:
            continue

        # 40일 평균 거래량
        avg_volume = df['Volume'].iloc[-41:-1].mean()
        today_volume = df['Volume'].iloc[-1]

        if avg_volume <= 0:
            continue

        volume_ratio = today_volume / avg_volume

        # 2배 이상
        if volume_ratio < 2:
            continue

        current_price = int(df['Close'].iloc[-1])
        prev_price = float(df['Close'].iloc[-2])
        change_rate = (current_price - prev_price) / prev_price * 100 if prev_price > 0 else 0

        # 12% 이상 장대양봉
        if change_rate < 12:
            continue

        # 150일선 계산
        ma150 = None
        above_ma150 = False
        if len(df) >= 150:
            ma150 = int(df['Close'].rolling(150).mean().iloc[-1])
            above_ma150 = bool(current_price > ma150)

        results.append({
            'ticker': ticker,
            'name': name,
            'price': current_price,
            'change_rate': round(change_rate, 2),
            'volume_ratio': round(volume_ratio, 1),
            'volume_rank': 0,
            'ma150': ma150,
            'above_ma150': above_ma150,
            'market_cap': int(market_cap),
            'updated_at': datetime.now().isoformat()
        })

    # 거래량 배수 높은 순 정렬
    results.sort(key=lambda x: x['volume_ratio'], reverse=True)

    # 순위 설정
    for i, r in enumerate(results):
        r['volume_rank'] = i + 1

    print(f"[완료] 거래량 폭발 종목: {len(results)}개")

    return results


# ============================================================================
# 거래량 급감 스크리너
# ============================================================================

# 눌림목매매 설정
DRYUP_LOOKBACK = 20            # 급등일 탐색 기간 (거래일)
DRYUP_MIN_CHANGE = 10          # 최소 급등 변화율 (%)
DRYUP_VOLUME_MULTIPLE = 3      # 급등일 최소 거래량 배수
DRYUP_MIN_DAYS = 3             # 급등 후 최소 경과일 (오늘 기준)
DRYUP_MAX_DAYS = 10            # 급등 후 최대 경과일 (오늘 기준)
DRYUP_RECENT_DAYS = 3          # 최근 거래량 평균 기간
DRYUP_VOLUME_DECREASE = 60     # 거래량 감소율 임계값 (%)
DRYUP_CANDLE_MAX_UP = 2.0      # 급등 후 이후 캔들 최대 상승폭 (%) — 이 이상 튀면 이미 재급등
DRYUP_CANDLE_MAX_DOWN = 4.0    # 급등 후 이후 캔들 최대 하락폭 (%) — 이 이상 빠지면 하락 추세
DRYUP_MA_MAX_DAYS = 20         # OR 조건: 급등 후 최대 경과일 (9~20거래일)
DRYUP_MA_PROXIMITY = 0.015     # OR 조건: MA20 근접 허용범위 (1.5%, 종가 기준)

def screen_volume_dry_up(stocks: pd.DataFrame) -> List[Dict]:
    """
    눌림목매매 스크리너 (오늘 기준 실시간 체크)

    [조건 A] 단기눌림 — 3~10거래일
        장대양봉: 변화율 >= 10% + 양봉 + 거래량 >= 20일 평균 × 3배
        이후 캔들 종가: 장대양봉 종가 대비 -4% ~ +2% 구간 유지
        거래량 급감: 최근 3거래일 평균 <= 장대양봉 거래량 × 40%

    [조건 B] MA20 접근 (OR) — 9~20거래일
        장대양봉: 동일 (10% + 양봉 + 3배)
        거래량 급감: 동일 (최근 3거래일 평균 <= 40%)
        현재 종가: MA20 이상 ~ MA20 × 1.015 이하 (1.5% 이내 위 접근)
        MA20 하향 돌파 없음: 급등봉 이후 모든 종가 >= MA20
    """
    print("\n[눌림목매매 스크리너 시작]")
    results = []

    for idx, row in stocks.iterrows():
        ticker = row.get('Code', row.get('Symbol', ''))
        name = row.get('Name', '')
        market_cap = row.get('MarketCap', 0)

        if not ticker:
            continue

        df = get_ohlcv(ticker, 200)
        if df is None or len(df) < 30:
            continue

        today_idx = len(df) - 1
        today_close = float(df['Close'].iloc[today_idx])

        # 급등봉 탐색 (3~10거래일 전)
        found_result = None

        for days_ago in range(DRYUP_MIN_DAYS, DRYUP_MAX_DAYS + 1):
            explosion_idx = today_idx - days_ago

            if explosion_idx < DRYUP_LOOKBACK:
                continue

            prev_close = df['Close'].iloc[explosion_idx - 1]
            curr_close = df['Close'].iloc[explosion_idx]
            curr_open = df['Open'].iloc[explosion_idx]
            curr_volume = df['Volume'].iloc[explosion_idx]

            if prev_close <= 0:
                continue

            change = (curr_close - prev_close) / prev_close * 100

            # 급등봉 조건1: 변화율 >= 10%
            if change < DRYUP_MIN_CHANGE:
                continue

            # 급등봉 조건2: 양봉
            if curr_close <= curr_open:
                continue

            # 급등봉 조건3: 거래량 >= 20일 평균 × 3배
            avg_volume_20d = df['Volume'].iloc[explosion_idx - DRYUP_LOOKBACK:explosion_idx].mean()
            if avg_volume_20d <= 0:
                continue
            volume_ratio = curr_volume / avg_volume_20d
            if volume_ratio < DRYUP_VOLUME_MULTIPLE:
                continue

            explosion_volume = curr_volume

            # 급등 이후 캔들 종가 필터: 장대양봉 종가 대비 -4% ~ +2% 구간에 있어야 함 (벡터화)
            post_closes = df['Close'].iloc[explosion_idx + 1:today_idx + 1]
            if len(post_closes) > 0:
                pct = (post_closes - curr_close) / curr_close * 100
                if (pct > DRYUP_CANDLE_MAX_UP).any() or (pct < -DRYUP_CANDLE_MAX_DOWN).any():
                    continue

            # 오늘 기준 거래량 급감 체크
            vol_start = max(explosion_idx + 1, today_idx - DRYUP_RECENT_DAYS + 1)
            post_volumes = df['Volume'].iloc[vol_start:today_idx + 1]
            if len(post_volumes) < 1:
                continue

            recent_avg_volume = post_volumes.mean()
            if pd.isna(recent_avg_volume) or explosion_volume <= 0:
                continue

            volume_decrease_rate = (1 - recent_avg_volume / explosion_volume) * 100
            if volume_decrease_rate < DRYUP_VOLUME_DECREASE:
                continue

            # 모든 조건 통과 (조건 A: 단기눌림)
            found_result = {
                'explosion_day': df.index[explosion_idx],
                'explosion_change': change,
                'explosion_volume_ratio': volume_ratio,
                'explosion_volume': explosion_volume,
                'days_from_explosion': days_ago,
                'volume_decrease_rate': volume_decrease_rate,
                'pattern_type': 'candle_range',
                'ma20_distance': None,
            }
            break  # 가장 최근 급등봉 기준으로만 체크

        # 조건 B (OR): MA20 접근 — 9~20거래일
        if not found_result and today_idx >= 20:
            ma20_series = df['Close'].rolling(20).mean()
            today_ma20 = float(ma20_series.iloc[today_idx])

            if not pd.isna(today_ma20) and today_ma20 > 0:
                # 현재 종가가 MA20 ~ MA20 × 1.015 이내 (종가 기준)
                if today_ma20 <= today_close <= today_ma20 * (1 + DRYUP_MA_PROXIMITY):
                    for days_ago in range(9, DRYUP_MA_MAX_DAYS + 1):
                        explosion_idx = today_idx - days_ago

                        if explosion_idx < DRYUP_LOOKBACK:
                            continue

                        prev_close = df['Close'].iloc[explosion_idx - 1]
                        curr_close = df['Close'].iloc[explosion_idx]
                        curr_open = df['Open'].iloc[explosion_idx]
                        curr_volume = df['Volume'].iloc[explosion_idx]

                        if prev_close <= 0:
                            continue

                        change = (curr_close - prev_close) / prev_close * 100

                        if change < DRYUP_MIN_CHANGE:
                            continue
                        if curr_close <= curr_open:
                            continue

                        avg_volume_20d = df['Volume'].iloc[explosion_idx - DRYUP_LOOKBACK:explosion_idx].mean()
                        if avg_volume_20d <= 0:
                            continue
                        volume_ratio = curr_volume / avg_volume_20d
                        if volume_ratio < DRYUP_VOLUME_MULTIPLE:
                            continue

                        explosion_volume = curr_volume

                        # 거래량 급감
                        vol_start = max(explosion_idx + 1, today_idx - DRYUP_RECENT_DAYS + 1)
                        post_volumes = df['Volume'].iloc[vol_start:today_idx + 1]
                        if len(post_volumes) < 1:
                            continue
                        recent_avg_volume = post_volumes.mean()
                        if pd.isna(recent_avg_volume) or explosion_volume <= 0:
                            continue
                        volume_decrease_rate = (1 - recent_avg_volume / explosion_volume) * 100
                        if volume_decrease_rate < DRYUP_VOLUME_DECREASE:
                            continue

                        # MA20 하향 돌파 없음: 급등봉 다음날~오늘 종가 >= MA20
                        post_closes = df['Close'].iloc[explosion_idx + 1:today_idx + 1]
                        post_ma20 = ma20_series.iloc[explosion_idx + 1:today_idx + 1]
                        if (post_closes < post_ma20).any():
                            continue

                        ma20_distance = round((today_close / today_ma20 - 1) * 100, 2)
                        found_result = {
                            'explosion_day': df.index[explosion_idx],
                            'explosion_change': change,
                            'explosion_volume_ratio': volume_ratio,
                            'explosion_volume': explosion_volume,
                            'days_from_explosion': days_ago,
                            'volume_decrease_rate': volume_decrease_rate,
                            'pattern_type': 'ma20_approach',
                            'ma20_distance': ma20_distance,
                        }
                        break

        if not found_result:
            continue

        # 150일선 계산
        ma150 = None
        above_ma150 = False
        if len(df) >= 150:
            ma150 = int(df['Close'].rolling(150).mean().iloc[-1])
            above_ma150 = bool(today_close > ma150)

        # 등락률
        prev_price = float(df['Close'].iloc[-2])
        change_rate = (today_close - prev_price) / prev_price * 100 if prev_price > 0 else 0

        results.append({
            'ticker': ticker,
            'name': name,
            'price': int(today_close),
            'change_rate': round(change_rate, 2),
            'explosion_date': found_result['explosion_day'].strftime('%Y-%m-%d'),
            'explosion_change_rate': round(found_result['explosion_change'], 1),
            'explosion_volume_ratio': round(found_result['explosion_volume_ratio'], 1),
            'days_since_detected': found_result['days_from_explosion'],
            'volume_decrease_rate': int(found_result['volume_decrease_rate']),
            'pattern_type': found_result['pattern_type'],
            'ma20_distance': found_result['ma20_distance'],
            'volume_rank': 0,
            'ma150': ma150,
            'above_ma150': above_ma150,
            'market_cap': int(market_cap),
            'updated_at': datetime.now().isoformat()
        })

    # --- 기존 등록 종목 유지 (10거래일 이내) ---
    results = _preserve_prev_results(
        'volume_dry_up.json', results, DRYUP_MAX_DAYS,
        ref_date_key='explosion_date', days_since_key='days_since_detected', stocks=stocks,
        invalidate=_dryup_broken,
    )

    # 급등 후 경과일 오름차순, 같으면 거래량 감소율 높은 순
    results.sort(key=lambda x: (x['days_since_detected'], -x.get('volume_decrease_rate', 0)))

    for i, r in enumerate(results):
        r['volume_rank'] = i + 1

    print(f"[완료] 눌림목매매: {len(results)}개")

    return results


# ============================================================================
# 7. 낙폭과대 반등 스크리너 (52주 고가 대비 -40% + 바닥 상승)
# ============================================================================

FALLEN_DROP_THRESHOLD = 0.60  # 52주 고가 대비 60% 이하 (40% 이상 하락)
FALLEN_52W_PERIOD = 250       # 52주 ≈ 250거래일
FALLEN_LOW_PERIOD = 20        # 저가 비교 기간


def screen_fallen_rebound(stocks: pd.DataFrame) -> List[Dict]:
    """
    낙폭과대 반등 스크리너

    52주 고가 대비 40% 이상 하락했으나 바닥이 높아지는 종목을 발굴합니다.

    [조건]
        A. 현재가 < 52주 고가 × 60% (40% 이상 하락)
        C. 최근 20일 저가 > 이전 20일 저가 (바닥 상승 = Higher Low)
    """
    print("\n[낙폭과대 반등] 분석 시작...")

    # PER/PBR 데이터 로드 (financial_data.json)
    financial_data = {}
    financial_path = os.path.join(DATA_PATH, 'financial_data.json')
    if os.path.exists(financial_path):
        try:
            with open(financial_path, 'r', encoding='utf-8') as f:
                fin_json = json.load(f)
                financial_data = fin_json.get('data', {})
        except Exception as e:
            logging.warning(f"Failed to load financial data from {financial_path}: {e}")

    results = []
    required_days = FALLEN_52W_PERIOD + 10

    for _, row in stocks.iterrows():
        ticker = row.get('Code', row.get('Symbol', ''))
        name = row.get('Name', '')
        market_cap = row.get('MarketCap', 0)

        if not ticker:
            continue

        # PER/PBR from financial_data
        fin_info = financial_data.get(ticker, {})
        metrics = fin_info.get('metrics', {})
        per_list = metrics.get('per', [])
        pbr_list = metrics.get('pbr', [])
        per = per_list[0] if per_list else None
        pbr = pbr_list[0] if pbr_list else None

        df = get_ohlcv(ticker, required_days)
        if df is None or len(df) < FALLEN_52W_PERIOD:
            continue

        current_price = float(df['Close'].iloc[-1])

        # 52주 고가 (High 기준)
        high_52w = float(df['High'].iloc[-FALLEN_52W_PERIOD:].max())

        if high_52w <= 0:
            continue

        # A. 52주 고가 대비 40% 이상 하락
        drop_ratio = current_price / high_52w
        if drop_ratio > FALLEN_DROP_THRESHOLD:
            continue

        drop_percent = (1 - drop_ratio) * 100  # 하락률 (양수)

        # C. 바닥 상승 (Higher Low)
        # 이전 20일 저가 (21~40일 전)
        if len(df) < 41:
            continue
        prev_20d_low = float(df['Low'].iloc[-40:-20].min())
        # 최근 20일 저가 (1~20일 전)
        recent_20d_low = float(df['Low'].iloc[-20:].min())

        # 유효성 검사
        if prev_20d_low <= 0 or recent_20d_low <= 0:
            continue

        if recent_20d_low <= prev_20d_low:
            continue

        # 바닥 상승률
        low_rise_percent = (recent_20d_low - prev_20d_low) / prev_20d_low * 100

        # 150일선 계산
        ma150 = None
        above_ma150 = False
        if len(df) >= 150:
            ma150 = int(df['Close'].rolling(150).mean().iloc[-1])
            above_ma150 = bool(current_price > ma150)

        # 등락률
        prev_price = float(df['Close'].iloc[-2])
        change_rate = (current_price - prev_price) / prev_price * 100 if prev_price > 0 else 0

        results.append({
            'ticker': ticker,
            'name': name,
            'price': int(current_price),
            'change_rate': round(change_rate, 2),
            'high_52w': int(high_52w),
            'drop_percent': round(drop_percent, 1),
            'prev_low': int(prev_20d_low),
            'recent_low': int(recent_20d_low),
            'low_rise_percent': round(low_rise_percent, 1),
            'per': round(per, 1) if per and not pd.isna(per) else None,
            'pbr': round(pbr, 2) if pbr and not pd.isna(pbr) else None,
            'ma150': ma150,
            'above_ma150': above_ma150,
            'market_cap': int(market_cap),
            'updated_at': datetime.now().isoformat()
        })

    # 낙폭 큰 순서로 정렬
    results.sort(key=lambda x: x['drop_percent'], reverse=True)

    print(f"[완료] 낙폭과대 반등: {len(results)}개")

    return results


# ============================================================================
# 8. 52주 신고가 돌파 스크리너
# ============================================================================

HIGH_52W_PERIOD = 250  # 52주 ≈ 250거래일
MAX_DAYS_SINCE_BREAKOUT = 8  # 돌파 후 최대 거래일
HIGH_52W_GAP_DAYS = 15  # 52주 고가 최소 경과일 (오늘 기준 15거래일 이전~1년 사이)
BREAKOUT_THRESHOLD = 1.015  # 돌파 기준: 52주 고가 대비 1.5% 이상 종가 상승

def screen_new_high_52w(stocks: pd.DataFrame) -> List[Dict]:
    """
    52주 신고가를 돌파한 종목을 발굴합니다. + ML 예측

    [52주 고가 기준]
        - High(고가) 기준 250거래일 최고가

    [돌파 조건]
        1. 종가 > 52주 고가 (High 기준)
        2. 52주 고가 기록 후 20거래일+ 경과 (확립된 저항선)
        3. 현재가 > 150일선
        4. 150일선 우상향 (현재 150MA > 20일 전 150MA)
        5. 돌파 후 8거래일 이내
        6. 현재가 > 52주 고가 유지

    [ML 예측]
        - 예상수익: 돌파 후 20거래일 내 최고 수익률 예측
        - 성공확률: 15% 이상 상승할 확률 예측
    """
    print("\n[52주 신고가 돌파] 분석 시작...")

    # ML 모델 로드
    load_52w_models()
    if _kospi_data is None:
        load_kospi_data()

    market_latest = get_market_latest_date()

    results = []
    required_days = HIGH_52W_PERIOD + HIGH_52W_GAP_DAYS + 2
    MA150_PERIOD = 150
    MA150_SLOPE_DAYS = 20  # 150MA 우상향 판단 기간

    for _, row in stocks.iterrows():
        ticker = row.get('Code', row.get('Symbol', ''))
        name = row.get('Name', '')
        market_cap = row.get('MarketCap', 0)
        if not isinstance(market_cap, (int, float)):
            market_cap = 0

        if market_cap < MIN_MARKET_CAP:
            continue

        df = get_ohlcv(ticker, required_days + 50)
        if df is None or len(df) < required_days:
            continue

        # 종목 데이터가 시장 최신 거래일보다 뒤처지면 제외
        # (증분 업데이트 실패로 캐시가 오래된 종목 방어)
        if market_latest is not None and df.index[-1] < market_latest:
            continue

        close = df['Close']
        high = df['High']
        volume = df['Volume']

        if close.isna().sum() > 10:
            continue

        total_len = len(df)
        if total_len < MA150_PERIOD + MA150_SLOPE_DAYS:
            continue

        # --- 추세 필터: 150일선 위 + 우상향 ---
        ma150_now = close.iloc[-MA150_PERIOD:].mean()
        ma150_20ago = close.iloc[-(MA150_PERIOD + MA150_SLOPE_DAYS):-MA150_SLOPE_DAYS].mean()
        current_close = close.iloc[-1]

        if current_close <= ma150_now:
            continue
        if ma150_now <= ma150_20ago:
            continue

        # --- 돌파일 찾기 (각 날짜 기준 윈도우 + 갭 체크) ---
        breakout_date = None
        days_since = None
        breakout_idx = None
        breakout_close = None
        high_52w = None

        # 오늘만 스크리닝 (1~8일은 보존 로직이 유지)
        idx = total_len - 1
        day_end = idx - HIGH_52W_GAP_DAYS
        day_start = day_end - HIGH_52W_PERIOD
        if day_end < 0 or day_start < 0:
            continue

        day_high_prices = high.iloc[day_start:day_end]
        if day_high_prices.empty:
            continue
        day_high_52w = day_high_prices.max()
        if pd.isna(day_high_52w) or day_high_52w <= 0:
            continue

        # 15일 이내에 종가가 1.5%+ 돌파한 적 있으면 제외 (오래된 돌파)
        breakout_level = day_high_52w * BREAKOUT_THRESHOLD
        already_broken = False
        for gap_offset in range(1, HIGH_52W_GAP_DAYS + 1):
            gap_idx = idx - gap_offset
            if gap_idx >= 0 and close.iloc[gap_idx] > breakout_level:
                already_broken = True
                break
        if already_broken:
            continue

        # 갭 구간(최근 15일)의 장중 고가까지 넘어야 실제 52주 신고가
        # (윈도우가 오늘-15에서 끝나 최근 고점이 빠지므로 별도 확인)
        recent_high = high.iloc[day_end:idx].max()

        if current_close > breakout_level and current_close > recent_high:
            breakout_date = df.index[-1]
            days_since = 0
            breakout_idx = idx
            breakout_close = current_close
            high_52w = max(day_high_52w, recent_high)  # 표시·저항선은 실제 직전 52주 최고가

        if breakout_date is None:
            continue

        # --- 거래량 계산 (표시용, 임계값 조건 없음) ---
        if breakout_idx < 20:
            continue
        avg_vol_20 = volume.iloc[breakout_idx - 20:breakout_idx].mean()
        breakout_vol = volume.iloc[breakout_idx]

        # (돌파 후 하락해도 8거래일 이내면 표시)

        prev_close = close.iloc[-2] if len(close) >= 2 else current_close
        change_rate = (current_close - prev_close) / prev_close * 100 if prev_close > 0 else 0
        above_high_percent = (current_close - high_52w) / high_52w * 100
        vol_ratio = round(breakout_vol / avg_vol_20, 1) if avg_vol_20 > 0 else 0

        # 돌파종가대비 현재가
        vs_breakout_close = (current_close / breakout_close - 1) * 100 if breakout_close and breakout_close > 0 else 0

        # --- ML 피처 계산 (배치 예측용) ---
        features = None
        if _52w_models_loaded:
            features = calculate_52w_features(*_feature_frame(ticker, df, breakout_idx))

        results.append({
            'ticker': ticker,
            'name': name,
            'price': int(current_close),
            'change_rate': round(change_rate, 2),
            'high_52w': int(high_52w),
            'breakout_date': breakout_date.strftime('%Y-%m-%d'),
            'days_since': days_since,
            'above_high_percent': round(above_high_percent, 2),
            'volume_ratio': vol_ratio,
            'vs_breakout_close': round(vs_breakout_close, 2),
            'predicted_gain': None,
            'success_probability': None,
            'ai_score': 0.0,
            'market_cap': int(market_cap),
            'updated_at': datetime.now().isoformat(),
            '_features': features  # 임시 저장
        })

    # --- ML 배치 예측 (최적화) ---
    if _52w_models_loaded and results:
        features_list = [r['_features'] for r in results if r['_features'] is not None]
        valid_indices = [i for i, r in enumerate(results) if r['_features'] is not None]

        if features_list:
            predictions = predict_52w_ml_batch(features_list)
            for idx, (pg, sp) in zip(valid_indices, predictions):
                results[idx]['predicted_gain'] = round(pg, 1) if pg is not None else None
                results[idx]['success_probability'] = round(sp, 1) if sp is not None else None
                # AI 종합 점수 계산 (박스권 돌파와 동일 공식)
                if pg is not None and sp is not None:
                    gain_score = min(100, max(0, pg * 3))
                    results[idx]['ai_score'] = round(float(sp * 0.7 + gain_score * 0.3), 1)
                else:
                    results[idx]['ai_score'] = 0.0

    # 임시 피처 필드 제거
    for r in results:
        r.pop('_features', None)

    # --- 기존 등록 종목 유지 (8거래일 이내) ---
    results = _preserve_prev_results(
        'new_high_52w.json', results, MAX_DAYS_SINCE_BREAKOUT,
        ref_date_key='breakout_date', days_since_key='days_since', stocks=stocks,
        invalidate=_new_high_invalid,
    )

    # 돌파일 기준 정렬 (최신순), 같은 날이면 성공확률 높은 순
    results.sort(key=lambda x: (x['days_since'], -(x['success_probability'] or 0)))
    print(f"[완료] 52주 신고가 돌파: {len(results)}개 (ML: {'활성화' if _52w_models_loaded else '비활성화'})")
    return results


# ============================================================================
# 7-2. 52주 신고가 근접 스크리너
# ============================================================================

NEAR_HIGH_52W_THRESHOLD = 5.0  # 괴리율 임계값 (%), HTML에서 기본 3%로 필터
NEAR_HIGH_MAX_DAYS = 8  # 8거래일 룩백

def screen_near_high_52w(stocks: pd.DataFrame) -> List[Dict]:
    """
    52주 신고가에 근접했던 종목을 발굴합니다 (8거래일 이내). + ML 예측

    [52주 고가 기준]
        - High(고가) 기준 250거래일 최고가 (HIGH_52W_PERIOD 재사용)

    [조건]
        1. 8거래일 이내에 52주 고가 NEAR_HIGH_52W_THRESHOLD% 이내에 진입한 적 있음
        2. 52주 고가 기록일로부터 20거래일 이상 경과 (확립된 저항선)
        3. 시가총액 1000억 이상

    [출력]
        - status: 'active' (구간 내), 'breakout' (52주 돌파), 'dropped' (이탈)
        - days_since: 최초 진입 후 경과 거래일 (0=오늘)
        - percent_from_high: 현재 괴리율

    [ML 예측]
        - predicted_gain: 20거래일 내 최고 수익률 예측
        - breakout_probability: 10거래일 내 돌파 확률 예측
    """
    print("\n[52주 신고가 근접] 분석 시작...")

    # ML 모델 로드
    load_near_high_models()
    if _kospi_data is None:
        load_kospi_data()

    market_latest = get_market_latest_date()

    results = []
    required_days = HIGH_52W_PERIOD + NEAR_HIGH_MAX_DAYS + 30

    for _, row in stocks.iterrows():
        ticker = row.get('Code', row.get('Symbol', ''))
        name = row.get('Name', '')
        market_cap = row.get('MarketCap', 0)
        if not isinstance(market_cap, (int, float)):
            market_cap = 0

        if market_cap < MIN_MARKET_CAP:
            continue

        df = get_ohlcv(ticker, required_days + 50)
        if df is None or len(df) < HIGH_52W_PERIOD + NEAR_HIGH_MAX_DAYS + 20:
            continue

        # 종목 데이터가 시장 최신 거래일보다 뒤처지면 제외
        if market_latest is not None and df.index[-1] < market_latest:
            continue

        close = df['Close']
        high = df['High']
        volume = df['Volume']

        if close.isna().sum() > 10:
            continue

        total_len = len(df)
        current_close = close.iloc[-1]

        # --- 52주 신고가 계산 (오늘 기준 [오늘-260 ~ 오늘-10] 윈도우) ---
        end_idx = total_len - 1 - HIGH_52W_GAP_DAYS
        start_idx = end_idx - HIGH_52W_PERIOD
        if end_idx < 0 or start_idx < 0:
            continue

        high_window = high.iloc[start_idx:end_idx]
        if high_window.empty:
            continue

        high_52w = high_window.max()
        if pd.isna(high_52w) or high_52w <= 0:
            continue

        # 52주 신고가 기록일
        high_52w_idx = high_window.idxmax()
        high_52w_date = high_52w_idx.strftime('%Y-%m-%d') if high_52w_idx is not None else None

        # 오늘 포함 10일 이내에 1.5%+ 돌파한 적 있으면 제외 (돌파 스크리너와 기준 일치)
        ever_broken = False
        for gap_day in range(0, HIGH_52W_GAP_DAYS + 1):
            gap_idx = total_len - 1 - gap_day
            if gap_idx >= 0 and close.iloc[gap_idx] > high_52w * BREAKOUT_THRESHOLD:
                ever_broken = True
                break
        if ever_broken:
            continue

        # 갭 구간(최근 15일, 오늘 포함) 장중 고가가 이미 52주 고가를 넘었으면 '미돌파 근접'이 아님
        if high.iloc[end_idx:].max() > high_52w:
            continue

        # 현재가가 high_52w 대비 -10% 이상 이탈하면 제외
        if current_close < high_52w * 0.9:
            continue

        # 9일 전(룩백 직전)에도 이미 근접 구간이면 제외
        pre_idx = total_len - 1 - (NEAR_HIGH_MAX_DAYS + 1)
        if pre_idx >= 0:
            pre_close = close.iloc[pre_idx]
            pre_gap = (high_52w - pre_close) / high_52w * 100
            if 0 < pre_gap <= NEAR_HIGH_52W_THRESHOLD:
                continue

        # --- 8거래일 룩백: 근접 구간 최초 진입일 찾기 ---
        # 오늘만 근접 체크 (1~8일은 보존 로직이 유지)
        current_gap_pct = (high_52w - current_close) / high_52w * 100
        if current_gap_pct > NEAR_HIGH_52W_THRESHOLD or current_close >= high_52w:
            continue  # 오늘 근접 구간 아님

        days_since = 0
        entry_idx = total_len - 1

        # 오늘만 스크리닝 → 항상 active (breakout/dropped은 보존 로직에서 갱신)
        current_gap = (high_52w - current_close) / high_52w * 100
        status = 'active'
        percent_from_high = -current_gap

        # 등락률
        prev_close = close.iloc[-2] if len(close) >= 2 else current_close
        change_rate = (current_close - prev_close) / prev_close * 100 if prev_close > 0 else 0

        # 거래량비
        if total_len >= 21:
            avg_vol_20 = volume.iloc[-21:-1].mean()
            current_vol = volume.iloc[-1]
            vol_ratio = round(current_vol / avg_vol_20, 1) if avg_vol_20 > 0 else 0
        else:
            vol_ratio = 0

        # --- ML 피처 계산 (진입 시점 기준) ---
        features = None
        if _near_high_models_loaded and entry_idx is not None:
            features = calculate_near_high_features(df, entry_idx, high_52w)

        # entry_date: 근접 구간 최초 진입일 (보존 로직용)
        entry_date = df.index[entry_idx].strftime('%Y-%m-%d') if entry_idx is not None else None

        results.append({
            'ticker': ticker,
            'name': name,
            'price': int(current_close),
            'change_rate': round(change_rate, 2),
            'high_52w': int(high_52w),
            'percent_from_high': round(percent_from_high, 2),
            'high_52w_date': high_52w_date,
            'entry_date': entry_date,
            'status': status,
            'days_since': days_since,
            'volume_ratio': vol_ratio,
            'predicted_gain': None,
            'breakout_probability': None,
            'ai_score': 0.0,
            'market_cap': int(market_cap),
            'updated_at': datetime.now().isoformat(),
            '_features': features,  # 임시 저장
        })

    # --- ML 배치 예측 ---
    if _near_high_models_loaded and results:
        features_list = [r['_features'] for r in results if r['_features'] is not None]
        valid_indices = [i for i, r in enumerate(results) if r['_features'] is not None]

        if features_list:
            predictions = predict_near_high_ml_batch(features_list)
            for idx, (pg, bp) in zip(valid_indices, predictions):
                results[idx]['predicted_gain'] = round(pg, 1) if pg is not None else None
                results[idx]['breakout_probability'] = round(bp, 1) if bp is not None else None
                if pg is not None and bp is not None:
                    gain_score = min(100, max(0, pg * 3))
                    results[idx]['ai_score'] = round(float(bp * 0.7 + gain_score * 0.3), 1)
                else:
                    results[idx]['ai_score'] = 0.0

    # 임시 피처 필드 제거
    for r in results:
        r.pop('_features', None)

    # --- 기존 등록 종목 유지 (8거래일 이내) ---
    results = _preserve_prev_results(
        'near_high_52w.json', results, NEAR_HIGH_MAX_DAYS,
        ref_date_key='entry_date', days_since_key='days_since', stocks=stocks,
        invalidate=_near_high_invalid,
    )

    # 정렬: active → breakout → dropped, 각 그룹 내에서 신고가에 가까운 순
    status_order = {'active': 0, 'breakout': 1, 'dropped': 2}
    results.sort(key=lambda x: (status_order.get(x['status'], 9), abs(x['percent_from_high'])))
    print(f"[완료] 52주 신고가 근접: {len(results)}개 (ML: {'활성화' if _near_high_models_loaded else '비활성화'})")
    return results


# ============================================================================
# 8. 업종별 4단계 스크리너 (KRX 업종지수 기준, 와인스테인 4단계)
# ============================================================================

SECTOR_MA_PERIOD = 150          # 30주선 ≈ 150거래일
SECTOR_SLOPE_PERIOD = 20        # 기울기 = MA150의 20거래일 변화율(%)
SECTOR_SLOPE_THRESHOLD = 1.0    # |기울기| ≤ 1.0% 이면 '평평'

# KRX 업종지수 (pykrx 지수 코드). 규모(대/중/소형)·스타일(코스피200 등)·
# 종합(코스피/코스닥)·광역 집계(제조)·소속부 지수는 제외한 순수 업종만 사용.
KRX_SECTOR_INDICES = {
    '코스피': ['1005', '1006', '1007', '1008', '1009', '1010', '1011', '1012', '1013',
             '1014', '1015', '1016', '1017', '1018', '1019', '1020', '1021', '1024',
             '1025', '1026', '1045', '1046', '1047'],
    '코스닥': ['2012', '2026', '2027', '2029', '2031', '2037', '2056', '2058', '2062',
             '2063', '2065', '2066', '2067', '2068', '2070', '2072', '2074', '2075',
             '2077', '2114', '2118'],
}


def _weinstein_stage(price: float, ma: float, slope: float, prev_slope: Optional[float]) -> Tuple[int, str]:
    """와인스테인 4단계 판별 (Stan Weinstein, "Secrets for Profiting in Bull and Bear Markets").

    T = SECTOR_SLOPE_THRESHOLD(1.0%), slope = MA150 20일 변화율, prev_slope = 그 직전 20일 변화율
      2단계(상승):  slope > +T  그리고 종가 > MA150   (상승하는 30주선 위)
      4단계(쇠퇴):  slope < -T  그리고 종가 < MA150   (하락하는 30주선 아래)
      3단계(최정상): 위 둘이 아니면서 30주선이 상승 중이었음 (slope > T 또는 prev_slope > T)
                    → 상승 이평 위 모멘텀 둔화/이평 이탈 = 천장권
      1단계(기초):  그 외 (평평한 이평 위 횡보, 하락 이평 위 반등 등 바닥권)
    """
    T = SECTOR_SLOPE_THRESHOLD
    if slope > T and price > ma:
        return 2, "상승"
    if slope < -T and price < ma:
        return 4, "쇠퇴"
    if slope > T or (prev_slope is not None and prev_slope > T):
        return 3, "최정상"
    return 1, "기초"


def screen_sector_stage() -> List[Dict]:
    """업종별 4단계 스크리너 — KRX 업종지수(pykrx) 종가로 와인스테인 단계 판별.

    pykrx 1.2+ 는 KRX 로그인이 필요하다 (환경변수 KRX_ID / KRX_PW).
    업종이 0개면 RuntimeError — 빈 JSON 저장으로 조용히 망가지지 않게 한다.
    """
    from pykrx import stock

    print("\n[업종별 4단계] 분석 시작 (KRX 업종지수)...")
    end = datetime.now().strftime('%Y%m%d')
    start = (datetime.now() - timedelta(days=500)).strftime('%Y%m%d')
    min_len = SECTOR_MA_PERIOD + SECTOR_SLOPE_PERIOD * 2

    results = []
    req_delay = float(os.getenv('KRX_REQ_DELAY', '0') or 0)  # 로컬 저속 모드 (CI 는 0 → 기존 동작)
    for market, tickers in KRX_SECTOR_INDICES.items():
        for ticker in tickers:
            if req_delay:
                time.sleep(req_delay)
            try:
                name = stock.get_index_ticker_name(ticker)
                close = stock.get_index_ohlcv(start, end, ticker)['종가'].dropna()
            except Exception as e:
                logging.warning(f"KRX 업종지수 {ticker} 조회 실패: {e}")
                continue
            if len(close) < min_len:
                continue

            ma = close.rolling(SECTOR_MA_PERIOD).mean()
            price, ma_now = float(close.iloc[-1]), float(ma.iloc[-1])
            ma_20, ma_40 = ma.iloc[-1 - SECTOR_SLOPE_PERIOD], ma.iloc[-1 - SECTOR_SLOPE_PERIOD * 2]
            slope = (ma_now - ma_20) / ma_20 * 100
            prev_slope = (ma_20 - ma_40) / ma_40 * 100 if not pd.isna(ma_40) else None
            stage, stage_name = _weinstein_stage(price, ma_now, slope, prev_slope)
            return_3m = (price / float(close.iloc[-61]) - 1) * 100

            try:
                stock_count = len(stock.get_index_portfolio_deposit_file(ticker, close.index[-1].strftime('%Y%m%d')))
            except Exception:
                stock_count = None

            results.append({
                'sector_name': f"{market} {name}",
                'stage': stage,
                'stage_name': stage_name,
                'ma150_slope': round(slope, 2),
                'return_3m': round(return_3m, 2),
                'is_overheated': return_3m > 50,
                'current_price': round(price, 2),
                'ma150': round(ma_now, 2),
                'stock_count': stock_count,
                'updated_at': datetime.now().isoformat()
            })

    if not results:
        raise RuntimeError("업종별 4단계: KRX 업종지수 0개 — KRX_ID/KRX_PW 또는 pykrx 상태 확인 필요")

    # 2단계 우선, 그 다음 3개월 수익률 순
    results.sort(key=lambda x: (-x['stage'] if x['stage'] == 2 else x['stage'], -x['return_3m']))
    print(f"[완료] 업종별 4단계: {len(results)}개")
    return results


# ============================================================================
# 결과 저장 및 차트 데이터 생성
# ============================================================================



def _failed_breakout(level_key: str):
    """돌파 기준선(level_key) 대비 종가가 BREAKOUT_FAIL_PCT% 넘게 밀리면 무효."""
    def check(item: Dict, df: pd.DataFrame) -> bool:
        level = item.get(level_key)
        return bool(level) and df['Close'].iloc[-1] < level * (1 - BREAKOUT_FAIL_PCT / 100)
    return check


def _new_high_invalid(item: Dict, df: pd.DataFrame) -> bool:
    """돌파일 종가가 직전 15일 장중 고가를 못 넘었던 가짜 돌파이거나, 52주 고가 아래로 밀리면 무효."""
    bd = pd.Timestamp(item['breakout_date'])
    if bd in df.index:
        i = df.index.get_loc(bd)
        if i >= HIGH_52W_GAP_DAYS and df['Close'].iloc[i] <= df['High'].iloc[i - HIGH_52W_GAP_DAYS:i].max():
            return True
    return _failed_breakout('high_52w')(item, df)


def _near_high_invalid(item: Dict, df: pd.DataFrame) -> bool:
    """52주 고가 대비 10% 넘게 이탈했거나 이미 돌파(1.5%+)했으면 '근접'이 아님."""
    h = item.get('high_52w')
    c = df['Close'].iloc[-1]
    return bool(h) and (c < h * 0.9 or c > h * BREAKOUT_THRESHOLD)


def _dryup_broken(item: Dict, df: pd.DataFrame) -> bool:
    """눌림목: 급등봉 이후 종가가 -4%~+2% 구간을 벗어났거나(A), MA20 아래로 내려갔으면(B) 무효."""
    ed = pd.Timestamp(item['explosion_date'])
    if ed not in df.index:
        return False
    i = df.index.get_loc(ed)
    post = df['Close'].iloc[i + 1:]
    if item.get('pattern_type') == 'ma20_approach':
        ma20 = df['Close'].rolling(20).mean().iloc[i + 1:]
        return bool((post < ma20).any())
    pct = (post / df['Close'].iloc[i] - 1) * 100
    return bool((pct > DRYUP_CANDLE_MAX_UP).any() or (pct < -DRYUP_CANDLE_MAX_DOWN).any())


def _preserve_prev_results(
    json_filename: str,
    new_results: List[Dict],
    max_days: int,
    ref_date_key: str,
    days_since_key: str,
    stocks: pd.DataFrame = None,
    invalidate=None,
) -> List[Dict]:
    """
    기존 JSON에 등록된 종목을 max_days 이내이면 유지합니다.
    슬라이딩 윈도우 재계산으로 탈락하는 문제를 방지합니다.

    Args:
        json_filename: 기존 JSON 파일명 (e.g., 'new_high_52w.json')
        new_results: 새로 스크리닝된 결과 리스트
        max_days: 최대 유지 거래일 수
        ref_date_key: 기준 날짜 필드명 (e.g., 'breakout_date')
        days_since_key: 경과일 필드명 (e.g., 'days_since')
        stocks: 종목 DataFrame (시가총액 업데이트용, optional)
        invalidate: (prev_item, df) -> True 면 조건이 깨진 것으로 보고 보존하지 않음
    """
    prev_json_path = os.path.join(DATA_PATH, json_filename)
    prev_data = {}
    try:
        if os.path.exists(prev_json_path):
            with open(prev_json_path, 'r', encoding='utf-8') as f:
                prev_json = json.load(f)
            for item in prev_json.get('data', []):
                prev_data[item['ticker']] = item
    except Exception:
        return new_results

    if not prev_data:
        return new_results

    new_tickers = {r['ticker'] for r in new_results}
    preserved_count = 0

    for ticker, prev_item in prev_data.items():
        if ticker in new_tickers:
            continue
        try:
            ref_date_str = prev_item.get(ref_date_key)
            if not ref_date_str:
                continue
            df = get_ohlcv(ticker, max_days + 40)  # 무효화 검사(MA20, 돌파 전 15일) 여유분
            if df is None or len(df) < 2:
                continue

            # 종목 데이터가 시장 최신 거래일보다 뒤처지면 보존 제외
            # (오래된 캐시로 저장된 과거 JSON을 계속 유지하는 것 방지)
            market_latest = get_market_latest_date()
            if market_latest is not None and df.index[-1] < market_latest:
                continue

            ref_dt = pd.Timestamp(ref_date_str)
            trading_days_after = df.index[df.index > ref_dt]
            days_since_now = len(trading_days_after)
            if days_since_now > max_days:
                continue

            # 0일차(오늘)는 매 CI마다 신규 스크리너가 재판정하므로 보존 불필요
            # 장중 현재가만 돌파했다가 하락한 가짜 돌파도 이 로직으로 자동 제거됨
            if days_since_now == 0:
                continue

            # 원래 조건이 깨졌으면 보존하지 않음 (예: 돌파 실패, 눌림 구간 이탈)
            if invalidate is not None and invalidate(prev_item, df):
                continue

            # 현재가 업데이트
            close = df['Close']
            current_close = float(close.iloc[-1])
            prev_close = float(close.iloc[-2])
            change_rate = (current_close - prev_close) / prev_close * 100 if prev_close > 0 else 0

            preserved = dict(prev_item)
            preserved['price'] = int(current_close)
            preserved['change_rate'] = round(change_rate, 2)
            preserved[days_since_key] = days_since_now
            preserved['updated_at'] = datetime.now().isoformat()

            # 52주 고가 기반 필드 업데이트 (돌파 + 근접 공통)
            high_52w_val = prev_item.get('high_52w')
            if high_52w_val and high_52w_val > 0:
                # 돌파 강도 (돌파용)
                preserved['above_high_percent'] = round((current_close - high_52w_val) / high_52w_val * 100, 2)
                # 괴리율 + 상태 (근접용)
                if 'percent_from_high' in prev_item:
                    current_gap = (high_52w_val - current_close) / high_52w_val * 100
                    preserved['percent_from_high'] = round(-current_gap, 2)
                    if current_close >= high_52w_val:
                        preserved['status'] = 'breakout'
                    elif current_gap <= 5.0:
                        preserved['status'] = 'active'
                    else:
                        preserved['status'] = 'dropped'
            # 돌파종가대비 (돌파용)
            breakout_date_str = prev_item.get('breakout_date')
            if breakout_date_str:
                try:
                    bd = pd.Timestamp(breakout_date_str)
                    if bd in df.index:
                        bc = float(df.loc[bd, 'Close'])
                        if bc > 0:
                            preserved['vs_breakout_close'] = round((current_close / bc - 1) * 100, 2)
                except Exception:
                    pass

            # 시가총액 업데이트
            if stocks is not None:
                col = 'Code' if 'Code' in stocks.columns else 'Symbol'
                stock_row = stocks[stocks[col] == ticker]
                if not stock_row.empty:
                    mc = stock_row.iloc[0].get('MarketCap', preserved.get('market_cap', 0))
                    if isinstance(mc, (int, float)):
                        preserved['market_cap'] = int(mc)

            new_results.append(preserved)
            preserved_count += 1
        except Exception:
            continue

    if preserved_count > 0:
        print(f"  기존 종목 유지: {preserved_count}개")

    return new_results


def save_results(results: List[Dict], filename: str, screened_from: int) -> None:
    """결과를 JSON 파일로 저장합니다."""
    now = datetime.now().isoformat()
    market_date = get_market_latest_date()

    output = {
        'meta': {
            'lastUpdated': now,
            'marketDate': market_date.strftime('%Y-%m-%d') if market_date is not None else None,  # 시세 기준 거래일
            'totalCount': len(results),
            'screened_from': screened_from
        },
        'data': results[:300]  # 최대 300개 저장
    }

    filepath = os.path.join(DATA_PATH, filename)
    with open(filepath, 'w', encoding='utf-8') as f:
        json.dump(output, f, ensure_ascii=False, indent=2)

    print(f"  저장: {filename} ({len(results)}개)")


def _fetch_chart_data_single(ticker: str) -> tuple:
    """단일 종목 차트 데이터 (병렬 실행용). 저장소에서 만든 _DATA_CACHE(~3년) 사용.
    캐시에 없는 종목(상장폐지 등 저장소 밖)만 FDR 로 개별 조회."""
    try:
        df = get_ohlcv(ticker, ohlcv_store.KEEP_DAYS)
        if df is None:
            try:
                # 소켓 타임아웃은 generate_chart_data()에서 전역으로 설정됨 (30초)
                start_date = datetime.now() - timedelta(days=1100)
                df = fdr.DataReader(ticker, start_date.strftime('%Y-%m-%d'))
            except Exception:
                df = None
        if df is None or len(df) < 10:
            return (ticker, None)

        df = df.dropna(subset=['Open', 'High', 'Low', 'Close', 'Volume'])
        if len(df) < 10:
            return (ticker, None)

        # 벡터화 변환 (iterrows 대비 ~10x 빠름)
        result = df[['Open', 'High', 'Low', 'Close', 'Volume']].copy()
        result.columns = ['open', 'high', 'low', 'close', 'volume']
        result = result.astype(int)
        result.insert(0, 'date', df.index.strftime('%Y-%m-%d'))
        return (ticker, result.to_dict(orient='records'))
    except Exception:
        return (ticker, None)


def generate_chart_data(all_results: List[List[Dict]]) -> None:
    """스크리너 결과에 포함된 모든 종목의 차트 데이터를 생성합니다."""
    import socket
    # fdr.DataReader() hang 방지: 소켓 타임아웃 30초 (멀티스레드 환경에서 1회만 설정)
    socket.setdefaulttimeout(30)

    print("\n[차트 데이터 생성] 실행 중...", flush=True)

    # 모든 결과에서 고유 종목 추출
    tickers = set()
    for results in all_results:
        for r in results:
            tickers.add(r['ticker'])

    ticker_list = sorted(tickers)
    total = len(ticker_list)
    print(f"  총 {total}개 종목 차트 데이터 생성 (병렬 50스레드)", flush=True)

    chart_data = {}
    done = 0
    with ThreadPoolExecutor(max_workers=50) as executor:
        futures = {executor.submit(_fetch_chart_data_single, t): t for t in ticker_list}
        for future in as_completed(futures):
            ticker, data = future.result()
            if data:
                chart_data[ticker] = data
            done += 1
            if done % 50 == 0 or done == total:
                print(f"  진행: {done}/{total} ({len(chart_data)}개 수집)", flush=True)

    filepath = os.path.join(DATA_PATH, 'chart_data.json')
    with open(filepath, 'w', encoding='utf-8') as f:
        json.dump(chart_data, f, ensure_ascii=False)

    print(f"  저장: chart_data.json ({len(chart_data)}개 종목)")


# ============================================================================
# 상승률 스크리너
# ============================================================================

def screen_price_rise(stocks: pd.DataFrame) -> List[Dict]:
    """
    상승률 상위 스크리너 — 최근 5거래일 각 상위 20종목
    days_ago=0이 오늘, 1이 1거래일 전, ..., 4가 4거래일 전.
    since_return: 진입일 종가 대비 현재가 등락률 (이후 움직임 추적용).
    """
    LOOKBACK_DAYS = 5
    TOP_N = 20

    # 재무 데이터 로드 (PER/PBR용)
    financial_data = {}
    financial_path = os.path.join(DATA_PATH, 'financial_data.json')
    if os.path.exists(financial_path):
        try:
            with open(financial_path, 'r', encoding='utf-8') as f:
                fin_json = json.load(f)
                financial_data = fin_json.get('data', fin_json)
        except Exception:
            pass

    # days_ago별 후보 리스트
    day_buckets: dict[int, list] = {d: [] for d in range(LOOKBACK_DAYS)}

    for _, row in stocks.iterrows():
        ticker = row['Code']
        name = row['Name']
        market_cap = row.get('MarketCap', 0)

        df = get_ohlcv(ticker, days=165)
        if df is None or len(df) < LOOKBACK_DAYS + 2:
            continue

        current_price = int(df['Close'].iloc[-1])

        # MA150 (현재 기준)
        ma150 = None
        above_ma150 = False
        if len(df) >= 150:
            ma150 = int(df['Close'].rolling(150).mean().iloc[-1])
            above_ma150 = bool(current_price > ma150)

        # PER/PBR
        per = pbr = None
        fd = financial_data.get(ticker, {})
        if fd:
            metrics = fd.get('metrics', fd)
            per_val = metrics.get('per')
            pbr_val = metrics.get('pbr')
            # 리스트인 경우 첫 번째 값 추출 (financial_data.json 구조)
            if isinstance(per_val, list):
                per_val = per_val[0] if per_val else None
            if isinstance(pbr_val, list):
                pbr_val = pbr_val[0] if pbr_val else None
            try:
                per = round(float(per_val), 1) if per_val is not None and not pd.isna(per_val) else None
            except (TypeError, ValueError):
                per = None
            try:
                pbr = round(float(pbr_val), 2) if pbr_val is not None and not pd.isna(pbr_val) else None
            except (TypeError, ValueError):
                pbr = None

        for days_ago in range(LOOKBACK_DAYS):
            if len(df) < days_ago + 2:
                continue

            entry_price = float(df['Close'].iloc[-(1 + days_ago)])
            prev_price  = float(df['Close'].iloc[-(2 + days_ago)])
            if prev_price <= 0 or entry_price <= 0:
                continue

            change_rate = (entry_price - prev_price) / prev_price * 100
            if change_rate <= 0:
                continue

            since_return = (current_price / entry_price - 1) * 100

            # 거래량비 (진입일 기준 20일 평균)
            entry_abs = len(df) - 1 - days_ago
            vol_entry = int(df['Volume'].iloc[entry_abs])
            avg_vol = df['Volume'].iloc[max(0, entry_abs - 21):entry_abs].mean()
            volume_ratio = round(vol_entry / avg_vol, 1) if avg_vol > 0 else 0

            day_buckets[days_ago].append({
                'ticker': ticker,
                'name': name,
                'price': current_price,
                'entry_price': int(entry_price),
                'change_rate': round(change_rate, 2),
                'since_return': round(since_return, 2),
                'days_ago': days_ago,
                'volume': vol_entry,
                'volume_ratio': volume_ratio,
                'market_cap': market_cap,
                'per': per,
                'pbr': pbr,
                'ma150': ma150,
                'above_ma150': above_ma150,
            })

    # 각 날짜별 상위 TOP_N 추출 후 합산 (오늘→4일전 순)
    results = []
    for days_ago in range(LOOKBACK_DAYS):
        day_buckets[days_ago].sort(key=lambda x: x['change_rate'], reverse=True)
        results.extend(day_buckets[days_ago][:TOP_N])

    return results


# ============================================================================
# 상한가 스크리너
# ============================================================================

LIMIT_UP_THRESHOLD = 29.5  # 가격제한폭 ±30% — 29.5% 이상이면 사실상 상한가


def screen_limit_up(stocks: pd.DataFrame) -> List[Dict]:
    """
    상한가 스크리너 — 당일 등락률이 LIMIT_UP_THRESHOLD(29.5%) 이상인 종목.
    (국내 가격제한폭 ±30% 기준, 종가 등락률로 판정)
    """
    # 재무 데이터 로드 (PER/PBR용)
    financial_data = {}
    financial_path = os.path.join(DATA_PATH, 'financial_data.json')
    if os.path.exists(financial_path):
        try:
            with open(financial_path, 'r', encoding='utf-8') as f:
                fin_json = json.load(f)
                financial_data = fin_json.get('data', fin_json)
        except Exception:
            pass

    results = []

    for _, row in stocks.iterrows():
        ticker = row['Code']
        name = row['Name']
        market_cap = row.get('MarketCap', 0)

        df = get_ohlcv(ticker, days=165)
        if df is None or len(df) < 2:
            continue

        current_price = float(df['Close'].iloc[-1])
        prev_price = float(df['Close'].iloc[-2])
        if prev_price <= 0 or current_price <= 0:
            continue

        change_rate = (current_price - prev_price) / prev_price * 100
        if change_rate < LIMIT_UP_THRESHOLD:
            continue

        # MA150 (현재 기준)
        ma150 = None
        above_ma150 = False
        if len(df) >= 150:
            ma150 = int(df['Close'].rolling(150).mean().iloc[-1])
            above_ma150 = bool(current_price > ma150)

        # 거래량비 (당일 / 직전 20일 평균)
        vol = int(df['Volume'].iloc[-1])
        avg_vol = df['Volume'].iloc[-21:-1].mean()
        volume_ratio = round(vol / avg_vol, 1) if avg_vol > 0 else 0

        # PER/PBR
        per = pbr = None
        fd = financial_data.get(ticker, {})
        if fd:
            metrics = fd.get('metrics', fd)
            per_val = metrics.get('per')
            pbr_val = metrics.get('pbr')
            if isinstance(per_val, list):
                per_val = per_val[0] if per_val else None
            if isinstance(pbr_val, list):
                pbr_val = pbr_val[0] if pbr_val else None
            try:
                per = round(float(per_val), 1) if per_val is not None and not pd.isna(per_val) else None
            except (TypeError, ValueError):
                per = None
            try:
                pbr = round(float(pbr_val), 2) if pbr_val is not None and not pd.isna(pbr_val) else None
            except (TypeError, ValueError):
                pbr = None

        results.append({
            'ticker': ticker,
            'name': name,
            'price': int(current_price),
            'prev_close': int(prev_price),
            'limit_price': int(round(prev_price * 1.3)),
            'change_rate': round(change_rate, 2),
            'volume': vol,
            'volume_ratio': volume_ratio,
            'market_cap': market_cap,
            'per': per,
            'pbr': pbr,
            'ma150': ma150,
            'above_ma150': above_ma150,
        })

    results.sort(key=lambda x: x['change_rate'], reverse=True)
    return results


# ============================================================================
# 메인 실행
# ============================================================================

def main():
    print("=" * 70)
    print("퀀트 주식 스크리너 v2.0")
    print(f"실행 시각: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print("=" * 70)

    total_start = time.time()

    # 날짜별 일봉 저장소 최신화 (실패 시 RuntimeError → non-zero 종료, 오래된 데이터로 조용히 성공하지 않음)
    global _STORE_DATES
    if FORCE_DOWNLOAD and ohlcv_store.DAILY_DIR.exists():
        if not os.getenv('KRX_API_KEY'):  # 백필 수단부터 확인 — 없으면 저장소를 지우기 전에 중단
            raise RuntimeError('--fresh 에는 KRX_API_KEY 가 필요하다')
        import shutil
        shutil.rmtree(ohlcv_store.DAILY_DIR)
    _STORE_DATES = ohlcv_store.update_store_naver()  # 은경 님 버전: 네이버 시세

    # 종목 리스트 조회
    stocks = get_stock_list()
    total_stocks = len(stocks)

    # 샘플링 (테스트용 - 전체 분석하려면 주석처리)
    # stocks = stocks.head(200)  # 테스트용

    print(f"\n분석 대상: {len(stocks)}개 종목 (전체 {total_stocks}개 중)")

    # 퀀트/대가 스크리너 결과 종목(차트용) — 유니버스 밖일 수 있어 함께 구성
    extra_files = ['value_stocks.json', 'ma60w_quality.json', 'magic_formula.json', 'multi_factor.json',
                   'buffett.json', 'ackman.json', 'lynch.json', 'graham.json',
                   # 은경 님 스캐너 결과도 차트를 볼 수 있게 (my_scanners/run_my.py 가 먼저 실행됨)
                   'my_analyzer.json', 'my_candle.json', 'my_ma.json', 'my_swing.json']
    extra_results = []
    for filename in extra_files:
        filepath = os.path.join(DATA_PATH, filename)
        if os.path.exists(filepath):
            try:
                with open(filepath, 'r', encoding='utf-8') as f:
                    for item in json.load(f).get('data', []):
                        extra_results.append({'ticker': item.get('ticker'), 'name': item.get('name')})
            except Exception as e:
                logging.warning(f"{filename} 로드 실패: {e}")

    # 데이터 사전 로딩 (저장소 → 종목별 DataFrame, 모든 스크리너에서 재사용)
    preload_all_data(stocks, [r['ticker'] for r in extra_results])

    try:
        # 병렬 실행을 위한 스크리너 정의
        from scripts.screeners.bottom_breakout import screen_bottom_breakout
        from scripts.screeners.ma_convergence import screen_ma_convergence

        # 캐시 래퍼 함수 (외부 스크리너에 공유 캐시 전달)
        def bottom_breakout_with_cache():
            """바닥 탈출 스크리너 (캐시 사용)"""
            return screen_bottom_breakout(stocks=stocks, get_data_func=get_ohlcv)

        def get_weekly_from_cache(ticker, weeks=150):
            """캐시된 일봉 데이터를 주봉으로 변환"""
            df = get_ohlcv(ticker, 800)
            if df is None or len(df) < 100:
                return None
            df_weekly = df.resample('W-FRI').agg({
                'Open': 'first',
                'High': 'max',
                'Low': 'min',
                'Close': 'last',
                'Volume': 'sum'
            }).dropna()
            if len(df_weekly) >= 100:
                return df_weekly
            return None

        def ma_convergence_with_cache():
            """이평선 수렴 스크리너 (캐시 사용)"""
            return screen_ma_convergence(stocks=stocks, get_data_func=get_ohlcv, get_weekly_func=get_weekly_from_cache)

        def run_screener(args):
            """스크리너 실행 래퍼 함수"""
            name, func, func_args, filename, total_count = args
            start = time.time()
            try:
                if func_args is None:
                    results = func()
                else:
                    results = func(func_args)
                save_results(results, filename, total_count)
                elapsed = time.time() - start
                return (name, results, elapsed)
            except Exception as e:
                logging.error(f"{name} 스크리너 오류: {e}")
                return (name, [], 0)

        # 스크리너 작업 목록 (이름, 함수, 인자, 파일명, 전체수)
        screener_tasks = [
            ('박스권 횡보', screen_box_range, stocks, 'box_range.json', len(stocks)),
            ('박스권 돌파 (거래량)', screen_box_breakout, stocks, 'box_breakout.json', len(stocks)),
            ('박스권 돌파 (단순)', screen_box_breakout_simple, stocks, 'box_breakout_simple.json', len(stocks)),
            ('풀백', screen_pullback, stocks, 'pullback.json', len(stocks)),
            ('거래량 폭발', screen_volume_explosion, stocks, 'volume_explosion.json', len(stocks)),
            ('상승률', screen_price_rise, stocks, 'price_rise.json', len(stocks)),
            ('상한가', screen_limit_up, stocks, 'limit_up.json', len(stocks)),
            ('거래량 급감', screen_volume_dry_up, stocks, 'volume_dry_up.json', len(stocks)),
            ('낙폭과대 반등', screen_fallen_rebound, stocks, 'fallen_rebound.json', len(stocks)),
            ('52주 신고가', screen_new_high_52w, stocks, 'new_high_52w.json', len(stocks)),
            ('52주 신고가 근접', screen_near_high_52w, stocks, 'near_high_52w.json', len(stocks)),
            ('업종별 4단계', screen_sector_stage, None, 'sector_stage.json', sum(len(v) for v in KRX_SECTOR_INDICES.values())),
            ('바닥 탈출', bottom_breakout_with_cache, None, 'bottom_breakout.json', len(stocks)),
            ('이평선 수렴', ma_convergence_with_cache, None, 'ma_convergence.json', len(stocks)),
        ]

        print(f"\n[병렬 스크리닝] {len(screener_tasks)}개 스크리너 실행 (스레드 {PARALLEL_SCREENER_WORKERS}개)...")

        # 병렬로 스크리너 실행
        screener_results = {}
        with ThreadPoolExecutor(max_workers=PARALLEL_SCREENER_WORKERS) as executor:
            futures = {executor.submit(run_screener, task): task[0] for task in screener_tasks}

            for future in as_completed(futures):
                name, results, elapsed = future.result()
                screener_results[name] = results
                print(f"  [완료] {name}: {len(results)}개 ({elapsed:.1f}초)")

        # 결과 추출
        box_range_results = screener_results.get('박스권 횡보', [])
        box_breakout_results = screener_results.get('박스권 돌파 (거래량)', [])
        box_breakout_simple_results = screener_results.get('박스권 돌파 (단순)', [])
        pullback_results = screener_results.get('풀백', [])
        vol_explosion_results = screener_results.get('거래량 폭발', [])
        price_rise_results = screener_results.get('상승률', [])
        limit_up_results = screener_results.get('상한가', [])
        vol_dry_up_results = screener_results.get('거래량 급감', [])
        fallen_rebound_results = screener_results.get('낙폭과대 반등', [])
        new_high_results = screener_results.get('52주 신고가', [])
        near_high_results = screener_results.get('52주 신고가 근접', [])
        sector_stage_results = screener_results.get('업종별 4단계', [])
        bottom_breakout_results = screener_results.get('바닥 탈출', [])
        ma_convergence_results = screener_results.get('이평선 수렴', [])

        if extra_results:
            print(f"  추가 스크리너 차트 데이터 포함: {len(extra_results)}개")

        # 차트 데이터 생성
        all_results = [
            box_range_results,
            box_breakout_results,
            box_breakout_simple_results,
            pullback_results,
            vol_explosion_results,
            price_rise_results,
            limit_up_results,
            vol_dry_up_results,
            fallen_rebound_results,
            new_high_results,
            near_high_results,
            bottom_breakout_results,
            ma_convergence_results,
            extra_results  # 저평가 우량주, 60주선 우량주 등 추가
        ]
        generate_chart_data(all_results)

        total_elapsed = time.time() - total_start

        print("\n" + "=" * 70)
        print("스크리너 결과 요약")
        print("=" * 70)
        print(f"  박스권 횡보: {len(box_range_results)}개")
        print(f"  박스권 돌파 (거래량): {len(box_breakout_results)}개")
        print(f"  박스권 돌파 (무관): {len(box_breakout_simple_results)}개")
        print(f"  풀백: {len(pullback_results)}개")
        print(f"  거래량 폭발: {len(vol_explosion_results)}개")
        print(f"  상승률: {len(price_rise_results)}개")
        print(f"  상한가: {len(limit_up_results)}개")
        print(f"  거래량 급감: {len(vol_dry_up_results)}개")
        print(f"  낙폭과대 반등: {len(fallen_rebound_results)}개")
        print(f"  52주 신고가: {len(new_high_results)}개")
        print(f"  52주 신고가 근접: {len(near_high_results)}개")
        print(f"  업종별 4단계: {len(sector_stage_results)}개")
        print(f"  바닥 탈출: {len(bottom_breakout_results)}개")
        print(f"  이평선 수렴: {len(ma_convergence_results)}개")
        print(f"\n총 실행 시간: {total_elapsed:.1f}초 ({total_elapsed/60:.1f}분)")
        print(f"API 호출: {ohlcv_store.CALLS}")
        print("=" * 70)

    finally:
        # 메모리 누수 방지를 위한 캐시 명시적 정리
        print("\n[정리] 캐시 메모리 해제 중...")
        clear_cache()
        print("  캐시 정리 완료")


if __name__ == '__main__':
    main()

