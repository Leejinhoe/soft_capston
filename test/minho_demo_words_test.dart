import 'package:fairytale_hyeonlim_merged/services/minho_demo_words.dart';
import 'package:flutter_test/flutter_test.dart';

void main() {
  test('첫 장 단어에서 조사를 분리하고 준비된 뜻을 찾는다', () {
    expect(MinhoDemoWords.normalize('분수에서'), '분수');
    expect(MinhoDemoWords.meaning('분수에서'), contains('물'));
    expect(MinhoDemoWords.normalize('전령이'), '전령');
    expect(MinhoDemoWords.meaning('전령이'), contains('소식'));
    expect(MinhoDemoWords.normalize('봉우리를'), '봉우리');
    expect(MinhoDemoWords.meaning('봉우리를'), contains('산이나 언덕'));
    expect(MinhoDemoWords.meaning('알수없는단어'), isNull);
  });
}
