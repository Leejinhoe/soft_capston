1. 실행전 구글 드라이브 데이터베이스 폴더에서 .env파일, database.py  다운로드 받기
2. .env 파일은 pubspec.yaml과 같은 위치에 두고, database.py는 backend 폴더에 둡니다.
3. 데이터베이스 저장을 위해 터미널에서 backend 폴더로 이동한 후 uvicorn main:app --reload로 실행합니다.
4. 로그인 확인은 flutter pub get 이후 flutter run -d chrome --web-port 3000 으로 실행하기


## Colab 통합 서버 연결
`ai_model/통합_실행용_서버.ipynb`를 Colab에서 실행합니다. DB 서버의
`backend/.env`에 터널 주소 `AI_API_BASE_URL`, 출력된 `QWEN_API_KEY`,
MongoDB 연결 문자열 `MONGO_URI`, 임의의 긴 `APP_AUTH_SECRET`을 설정합니다.
Flutter는 루트 `.env`의 `DB_API_BASE_URL`로 FastAPI에 연결합니다. 음성 인식·감정 분류를 직접 호출할 때는 루트 `AI_API_BASE_URL`에도 Colab 터널 주소를 설정합니다. 삽화에 통합 서버를 사용하려면 DB 서버에 `STORY_MEDIA_BACKEND=integrated`를 설정하세요.
실제 설정은 각 `.env.example`을 복사해 입력하세요.
노트북은 `JINHOELEE/qwen38-korean-full-story-lora`를 기본 강도 0.5로 불러옵니다.
