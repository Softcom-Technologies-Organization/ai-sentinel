package pro.softcom.aisentinel.application.pii.reporting.service;

import static org.junit.jupiter.api.Assertions.*;

import static pro.softcom.aisentinel.domain.pii.scan.ContentPiiDetection.DetectorSource.REGEX;

import org.junit.jupiter.api.Test;

import pro.softcom.aisentinel.domain.pii.scan.ContentPiiDetection;
import pro.softcom.aisentinel.domain.pii.scan.ContentPiiDetection.*;

import java.util.*;
import java.util.concurrent.atomic.AtomicInteger;

class ChunkedPiiDetectionTest {
    private static final String MARK = "é😀marker";
    private static final int SIZE = ChunkedPiiDetection.CORE;

    private static ContentPiiDetection response(String window) {
        var hits = new ArrayList<SensitiveData>();
        for (int i = window.indexOf(MARK); i >= 0; i = window.indexOf(MARK, i + MARK.length())) {
            hits.add(
                    new SensitiveData(
                            "TEST", "test", MARK, "", i, i + MARK.length(), 1.0, "", REGEX));
        }
        return ContentPiiDetection.builder()
                .sensitiveDataFound(hits)
                .detectorRunStats(List.of(new DetectorRunStat(REGEX, 3, hits.size(), 0, "")))
                .build();
    }

    @Test
    void coversEveryCodeUnitAndRebasesEveryMarkerExactlyOnce() {
        for (int length : new int[] {SIZE - 1, SIZE, SIZE + 1, 2 * SIZE, 3 * SIZE + 39}) {
            StringBuilder b = new StringBuilder(length);
            var random = new Random(13);
            while (b.length() < length) b.append((char) ('a' + random.nextInt(26)));
            Set<Integer> expected = new TreeSet<>();
            for (int pos : new int[] {0, SIZE - 2, 2 * SIZE - 1, length - MARK.length()}) {
                if (pos >= 0
                        && pos + MARK.length() <= length
                        && expected.stream().noneMatch(x -> Math.abs(x - pos) < MARK.length())) {
                    b.replace(pos, pos + MARK.length(), MARK);
                    expected.add(pos);
                }
            }
            String source = b.toString();
            var covered = new BitSet(length);
            var result =
                    ChunkedPiiDetection.analyze(
                            source,
                            window -> {
                                int offset = source.indexOf(window);
                                assertTrue(offset >= 0);
                                assertFalse(Character.isLowSurrogate(window.charAt(0)));
                                assertFalse(
                                        Character.isHighSurrogate(
                                                window.charAt(window.length() - 1)));
                                covered.set(offset, offset + window.length());
                                return response(window);
                            });
            assertEquals(length, covered.cardinality());
            assertEquals(
                    List.copyOf(expected),
                    result.sensitiveDataFound().stream()
                            .map(SensitiveData::startingPosition)
                            .toList());
        }
    }

    @Test
    void failsOnMissingBlockOrChangedDetectorSetAndCanReplayFromTheStart() {
        String text = "x".repeat(3 * SIZE) + MARK;
        for (int failAt = 1; failAt <= 4; failAt++) {
            int failure = failAt;
            var calls = new AtomicInteger();
            assertThrows(
                    IllegalStateException.class,
                    () ->
                            ChunkedPiiDetection.analyze(
                                    text,
                                    window -> {
                                        if (calls.incrementAndGet() == failure)
                                            throw new IllegalStateException("injected");
                                        return response(window);
                                    }));
            assertEquals(failure, calls.get());
        }
        var calls = new AtomicInteger();
        assertThrows(
                IllegalStateException.class,
                () ->
                        ChunkedPiiDetection.analyze(
                                text,
                                w ->
                                        calls.incrementAndGet() == 2
                                                ? ContentPiiDetection.builder()
                                                        .sensitiveDataFound(List.of())
                                                        .build()
                                                : response(w)));
        assertEquals(
                3 * SIZE,
                ChunkedPiiDetection.analyze(text, ChunkedPiiDetectionTest::response)
                        .sensitiveDataFound()
                        .getFirst()
                        .startingPosition());
    }

    @Test
    void halosIncludeRealSeparatorsAndNeverPresentATokenSuffixAsAStandaloneSecret() {
        int edge = SIZE - ChunkedPiiDetection.HALO;
        String token = "prefixSafeExample123";
        var b = new StringBuilder("x".repeat(2 * SIZE + 3000));
        b.setCharAt(SIZE - 1, ' '); // fixes the first core boundary at SIZE
        b.replace(edge - 8, edge - 6, "\r\n");
        b.replace(edge - 6, edge - 6 + token.length(), token);
        b.replace(SIZE + ChunkedPiiDetection.HALO + 3, SIZE + ChunkedPiiDetection.HALO + 5, "\r\n");
        b.replace(SIZE - 2 + 32, SIZE - 2 + 32 + MARK.length(), MARK);
        String document = b.toString();
        var sawIntactToken = new AtomicInteger();
        var result = ChunkedPiiDetection.analyze(document, window -> {
            assertFalse(window.startsWith("SafeExample123"));
            if (window.contains(token)) sawIntactToken.incrementAndGet();
            return response(window);
        });
        assertTrue(sawIntactToken.get() >= 2);
        assertEquals(List.of(SIZE + 30), result.sensitiveDataFound().stream()
                .map(SensitiveData::startingPosition).toList());
    }

    @Test
    void readsOriginalContextAgainBeforeAcceptingAnEdge() {
        int end = SIZE + ChunkedPiiDetection.HALO;
        String text = "x".repeat(end - 4) + "MARKLONG" + "x".repeat(SIZE);
        var calls = new AtomicInteger();
        var result = ChunkedPiiDetection.analyze(text, w -> {
            int n = calls.incrementAndGet();
            int pos = w.indexOf("MARK");
            String value = n == 1 ? "MARK" : "MARKLONG";
            var found = pos < 0 || n == 2 ? List.<SensitiveData>of()
                : List.of(new SensitiveData("TEST", "test", value, "", pos, pos + value.length(), 1.0, "", REGEX));
            return ContentPiiDetection.builder().sensitiveDataFound(found)
                .detectorRunStats(List.of(new DetectorRunStat(REGEX, 1, found.size(), 0, ""))).build();
        });
        assertTrue(calls.get() >= 4);
        assertEquals(1, result.sensitiveDataFound().size());
        assertEquals("MARKLONG", result.sensitiveDataFound().getFirst().value());
        assertEquals(end - 4, result.sensitiveDataFound().getFirst().startingPosition());
    }

    @Test
    void retainsUniqueDiscardedEvidenceAndRejectsUnresolvedClipping() {
        String text = "a".repeat(SIZE - 2) + MARK + "b".repeat(SIZE);
        var result =
                ChunkedPiiDetection.analyze(
                        text,
                        w -> {
                            var r = response(w);
                            var rejected =
                                    r.sensitiveDataFound().stream()
                                            .map(d ->
                                                    new DiscardedSensitiveData(
                                                            d, "FP", 1.0, "test"))
                                            .toList();
                            return ContentPiiDetection.builder()
                                    .sensitiveDataFound(List.of())
                                    .discardedByPostfilter(rejected)
                                    .detectorRunStats(r.detectorRunStats())
                                    .build();
                        });
        assertEquals(1, result.discardedByPostfilter().size());
        assertEquals(SIZE - 2, result.discardedByPostfilter().getFirst().data().startingPosition());
        var calls = new AtomicInteger();
        assertThrows(
                IllegalStateException.class,
                () ->
                        ChunkedPiiDetection.analyze(
                                text,
                                w -> {
                                    if (calls.incrementAndGet() > 1) return response(w);
                                    var edge =
                                            new SensitiveData(
                                                    "TEST",
                                                    "test",
                                                    w,
                                                    "",
                                                    0,
                                                    w.length(),
                                                    1.0,
                                                    "",
                                                    REGEX);
                                    return ContentPiiDetection.builder()
                                            .sensitiveDataFound(List.of(edge))
                                            .detectorRunStats(response(w).detectorRunStats())
                                            .build();
                                }));
    }
}
