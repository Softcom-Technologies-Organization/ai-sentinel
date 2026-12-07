package pro.softcom.aisentinel.application.pii.reporting.service;

import pro.softcom.aisentinel.domain.pii.scan.ContentPiiDetection;
import pro.softcom.aisentinel.domain.pii.scan.ContentPiiDetection.DetectorRunStat;
import pro.softcom.aisentinel.domain.pii.scan.ContentPiiDetection.DetectorSource;
import pro.softcom.aisentinel.domain.pii.scan.ContentPiiDetection.DiscardedSensitiveData;
import pro.softcom.aisentinel.domain.pii.scan.ContentPiiDetection.SensitiveData;

import java.util.ArrayList;
import java.util.EnumMap;
import java.util.EnumSet;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.NavigableMap;
import java.util.Objects;
import java.util.Set;
import java.util.TreeMap;
import java.util.function.Function;
import java.util.stream.Collectors;

/** One page/attachment stays one result. No caller can publish a partially processed document. */
public final class ChunkedPiiDetection {
    static final int CORE = 64 * 1024;
    static final int HALO = 2048;

    private ChunkedPiiDetection() {}

    public static boolean needsChunks(String text) {
        return text != null && text.length() > CORE;
    }

    public static ContentPiiDetection analyze(
            String text, Function<String, ContentPiiDetection> detect) {
        if (!needsChunks(text)) return detect.apply(text);
        var results = new Document();
        for (int start = 0; start < text.length(); ) {
            int end = boundary(text, start, CORE);
            int left = beforeSurrogate(text, Math.max(0, start - HALO));
            int right = beforeSurrogate(text, (int) Math.min(text.length(), (long) end + HALO));
            String window = text.substring(left, right);
            if (Thread.currentThread().isInterrupted())
                throw new IllegalStateException("Document analysis interrupted");
            results.accept(detect.apply(window), window, left, right < text.length());
            start = end;
        }
        return results.finish();
    }

    private static int beforeSurrogate(String text, int i) {
        return i > 0
                        && i < text.length()
                        && Character.isSurrogatePair(text.charAt(i - 1), text.charAt(i))
                ? i - 1
                : i;
    }

    private static int boundary(String text, int start, int size) {
        int end = (int) Math.min(text.length(), (long) start + size);
        if (end == text.length()) return end;
        // Prefer a word boundary without skipping the separator or splitting a Unicode pair.
        for (int i = end; i > end - 256; i--) {
            if (Character.isWhitespace(text.charAt(i - 1))) return i;
        }
        return beforeSurrogate(text, end);
    }

    private record Span(int start, int end, String type) implements Comparable<Span> {
        public int compareTo(Span other) {
            int c = Integer.compare(start, other.start);
            if (c == 0) c = Integer.compare(end, other.end);
            return c == 0 ? type.compareTo(other.type) : c;
        }
    }

    private record Hit(SensitiveData data, DiscardedSensitiveData discarded, int margin) {}

    private static final class Document {
        private final NavigableMap<Span, Hit> hits = new TreeMap<>();
        private final Map<DetectorSource, Long> durations = new LinkedHashMap<>();
        private final Map<DetectorSource, Integer> rawFound = new EnumMap<>(DetectorSource.class);
        private final Map<DetectorSource, Integer> reported = new EnumMap<>(DetectorSource.class);
        private final List<Span> clipped = new ArrayList<>();
        private Set<DetectorSource> expectedDetectors;
        private ContentPiiDetection first;

        void accept(ContentPiiDetection result, String window, int left, boolean hasRight) {
            Objects.requireNonNull(result, "Missing detection response");
            var sources = EnumSet.noneOf(DetectorSource.class);
            for (var stat : result.detectorRunStats()) {
                if (stat.failed())
                    throw new IllegalStateException(
                            "Detector " + stat.source() + " failed: " + stat.error());
                if (stat.source() != DetectorSource.POSTFILTER) sources.add(stat.source());
            }
            if (sources.isEmpty() || (first != null && !expectedDetectors.equals(sources))) {
                throw new IllegalStateException(
                        "Detector set missing or changed during document analysis");
            }
            if (first == null) {
                expectedDetectors = Set.copyOf(sources);
                first = result;
            }
            for (var stat : result.detectorRunStats()) {
                durations.merge(stat.source(), stat.durationMs(), Long::sum);
                rawFound.merge(stat.source(), stat.entitiesFound(), Integer::sum);
            }
            for (var data : result.sensitiveDataFound()) add(data, null, window, left, hasRight);
            for (var item : result.discardedByPostfilter())
                add(item.data(), item, window, left, hasRight);
        }

        private void add(
                SensitiveData d,
                DiscardedSensitiveData discard,
                String window,
                int left,
                boolean hasRight) {
            int start = d.startingPosition(), end = d.endingPosition();
            if (start < 0
                    || end <= start
                    || end > window.length()
                    || d.value() == null
                    || end - start != d.value().length()
                    || !window.startsWith(d.value(), start)) {
                throw new IllegalStateException("Detector returned an invalid document span");
            }
            reported.merge(d.source(), 1, Integer::sum);
            var key = new Span(left + start, left + end, d.type());
            int margin =
                    Math.min(
                            left == 0 ? Integer.MAX_VALUE : start,
                            hasRight ? window.length() - end : Integer.MAX_VALUE);
            if (margin == 0) {
                clipped.add(key);
                return;
            }
            String context =
                    String.format(
                            Locale.ROOT,
                            "Detected at startingPosition %d-%d (confidence: %.2f)",
                            key.start,
                            key.end,
                            d.confidenceScore());
            var shifted =
                    new SensitiveData(
                            d.type(),
                            d.typeLabel(),
                            d.value(),
                            context,
                            key.start,
                            key.end,
                            d.confidenceScore(),
                            d.selector(),
                            d.source());
            var candidate = new Hit(shifted, discard, margin);
            hits.merge(
                    key,
                    candidate,
                    (previous, next) -> next.margin > previous.margin ? next : previous);
        }

        ContentPiiDetection finish() {
            // An edge-only prediction can be a truncated identifier. Require an intact view from
            // its neighbour.
            for (var cut : clipped) {
                boolean covered =
                        hits
                                .headMap(new Span(cut.start, Integer.MAX_VALUE, ""), true)
                                .descendingMap()
                                .entrySet()
                                .stream()
                                .anyMatch(e ->
                                        e.getKey().type.equals(cut.type)
                                                && e.getKey().end >= cut.end);
                if (!covered)
                    throw new IllegalStateException("Unresolved detection at a chunk boundary");
            }
            List<SensitiveData> kept = new ArrayList<>();
            List<DiscardedSensitiveData> discarded = new ArrayList<>();
            Map<DetectorSource, Integer> counts = new EnumMap<>(DetectorSource.class);
            for (var hit : hits.values()) {
                counts.merge(hit.data.source(), 1, Integer::sum);
                if (hit.discarded == null) kept.add(hit.data);
                else
                    discarded.add(
                            new DiscardedSensitiveData(
                                    hit.data,
                                    hit.discarded.judgeVerdict(),
                                    hit.discarded.judgeConfidence(),
                                    hit.discarded.judgeReason()));
            }
            var stats = new ArrayList<DetectorRunStat>();
            for (var stage : durations.entrySet()) {
                DetectorSource source = stage.getKey();
                if (source == DetectorSource.POSTFILTER) {
                    stats.add(
                            new DetectorRunStat(
                                    source, stage.getValue(), hits.size(), discarded.size(), ""));
                } else {
                    // The service can merge coincident model outputs before sending the spans.
                    // Preserve those raw contributions, and count visible overlaps just once.
                    int mergedBeforeTransport =
                            Math.max(0, rawFound.get(source) - reported.getOrDefault(source, 0));
                    int found = counts.getOrDefault(source, 0) + mergedBeforeTransport;
                    stats.add(new DetectorRunStat(source, stage.getValue(), found, 0, ""));
                }
            }
            var summary =
                    kept.stream()
                            .collect(Collectors.toMap(SensitiveData::type, d -> 1, Integer::sum));
            return new ContentPiiDetection(
                    first.pageId(),
                    first.pageTitle(),
                    first.spaceKey(),
                    first.analysisDate(),
                    kept,
                    summary,
                    discarded,
                    stats);
        }
    }
}
