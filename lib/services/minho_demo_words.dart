import '../utils/korean_word_normalizer.dart';

class MinhoDemoWords {
  static const definitions = <String, String>{
    '마을': '사람들이 모여 함께 사는 곳이에요.',
    '광장': '사람들이 모일 수 있도록 넓게 만든 곳이에요.',
    '검': '싸움이나 연습에 사용하는 길고 곧은 무기예요.',
    '분수': '물을 위로 뿜어 올리도록 만든 시설이에요.',
    '가장자리': '어떤 곳의 바깥쪽 끝 부분이에요.',
    '엄지': '손가락 다섯 개 중 첫 번째로 굵은 손가락이에요.',
    '지붕': '비와 햇빛을 막아 주는 집의 맨 위 부분이에요.',
    '날개': '새나 곤충 등이 날 때 사용하는 몸의 부분이에요.',
    '그림자': '빛이 물체에 가려져 어둡게 보이는 모양이에요.',
    '성탑': '성에 높이 쌓아 올린 탑이에요.',
    '구름': '하늘에 떠 있는 작은 물방울이나 얼음 알갱이의 모임이에요.',
    '궁전': '왕이나 왕족이 사는 크고 아름다운 집이에요.',
    '전령': '소식이나 명령을 다른 곳에 전하는 사람이에요.',
    '장화': '발과 다리가 젖지 않도록 신는 긴 신발이에요.',
    '공주': '임금의 딸을 이르는 말이에요.',
    '산': '땅이 높이 솟아오른 곳이에요.',
    '봉우리': '산이나 언덕에서 가장 높이 솟아오른 부분이에요.',
    '바구니': '물건을 담을 수 있도록 엮어 만든 그릇이에요.',
    '아주머니': '어른 여자를 친근하게 부르는 말이에요.',
    '뿌리': '식물이 땅속에서 물과 양분을 빨아들이는 부분이에요.',
    '오후': '낮 열두 시부터 저녁까지의 시간이에요.',
    '손': '팔 끝에 있어 물건을 잡거나 만지는 몸의 부분이에요.',
  };

  static String normalize(String surface) {
    const particles = {
      '에서',
      '에게',
      '부터',
      '까지',
      '처럼',
      '으로',
      '하고',
      '이랑',
      '은',
      '는',
      '이',
      '가',
      '을',
      '를',
      '과',
      '와',
      '로',
      '도',
      '만',
      '의',
      '에',
    };
    if (definitions.containsKey(surface)) return surface;
    for (final word in definitions.keys) {
      if (surface.startsWith(word) &&
          particles.contains(surface.substring(word.length))) {
        return word;
      }
    }
    return KoreanWordNormalizer.lookupWord(surface);
  }

  static String? meaning(String surface) => definitions[normalize(surface)];
}
