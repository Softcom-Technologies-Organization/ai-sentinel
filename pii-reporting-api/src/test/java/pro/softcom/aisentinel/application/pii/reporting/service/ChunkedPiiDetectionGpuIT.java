package pro.softcom.aisentinel.application.pii.reporting.service;

import static org.junit.jupiter.api.Assertions.*;

import io.grpc.ManagedChannelBuilder;
import io.micrometer.core.instrument.simple.SimpleMeterRegistry;

import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.condition.EnabledIfEnvironmentVariable;

import pii_detection.PIIDetectionServiceGrpc;

import pro.softcom.aisentinel.infrastructure.pii.scan.adapter.out.GrpcPiiDetectorArmeriaClientAdapter;
import pro.softcom.aisentinel.infrastructure.pii.scan.adapter.out.config.PiiDetectorConfig;

import java.util.*;
import java.util.concurrent.atomic.AtomicInteger;

@EnabledIfEnvironmentVariable(named = "PII_GPU_TEST_PORT", matches = "[0-9]+")
class ChunkedPiiDetectionGpuIT {
    @Test
    void scansLargeUnicodeDocumentThroughRealGrpcAndRecoversItsWitnesses() {
        verifyDocument(Integer.parseInt(System.getenv().getOrDefault("PII_GPU_TEST_LENGTH", "21492003")));
    }

    @Test
    void twoConcurrentDocumentsKeepAllTheirWitnesses() throws Exception {
        try (var pool = java.util.concurrent.Executors.newFixedThreadPool(2)) {
            var first = pool.submit(() -> verifyDocument(356401));
            var second = pool.submit(() -> verifyDocument(421337));
            first.get(3, java.util.concurrent.TimeUnit.MINUTES);
            second.get(3, java.util.concurrent.TimeUnit.MINUTES);
        }
    }

    private void verifyDocument(int length) {
        int port = Integer.parseInt(System.getenv("PII_GPU_TEST_PORT"));
        var channel = ManagedChannelBuilder.forAddress("127.0.0.1", port).usePlaintext().build();
        var meters = new SimpleMeterRegistry();
        try {
            var client =
                    new GrpcPiiDetectorArmeriaClientAdapter(
                            new PiiDetectorConfig("127.0.0.1", port, 0.75f, 30000, 600000),
                            PIIDetectionServiceGrpc.newBlockingStub(channel),
                            meters);
            String phrase = "Le dossier de recette a été examiné par les équipes. ";
            var b = new StringBuilder(phrase.repeat(length / phrase.length() + 1));
            b.setLength(length);
            b.replace(0, 2, "😀");
            // Synthetic checksum-valid AVS example, recognised by the deterministic rule.
            String witness = "756.1234.5678.97";
            var starts =
                    new TreeSet<Integer>(
                            List.of(
                                    5,
                                    ChunkedPiiDetection.CORE - 4,
                                    length / 2,
                                    length - witness.length() - 1));
            for (int i = ChunkedPiiDetection.CORE / 2;
                    i + witness.length() < length;
                    i += ChunkedPiiDetection.CORE) {
                if (starts.floor(i) == null || i - starts.floor(i) > witness.length() + 1) {
                    if (starts.ceiling(i) == null || starts.ceiling(i) - i > witness.length() + 1)
                        starts.add(i);
                }
            }
            for (int i : starts) b.replace(i - 1, i + witness.length() + 1, " " + witness + " ");
            var calls = new AtomicInteger();
            var result =
                    ChunkedPiiDetection.analyze(
                            b.toString(),
                            w -> {
                                calls.incrementAndGet();
                                assertTrue(
                                        w.contains(witness),
                                        "Every request must contain a control");
                                var r = client.analyzeContent(w);
                                var sources =
                                        r.detectorRunStats().stream()
                                                .map(s -> s.source().name())
                                                .toList();
                                assertTrue(
                                        sources.containsAll(
                                                List.of("BARDS", "ETTIN", "CBX", "REGEX")),
                                        sources::toString);
                                assertTrue(
                                        r.detectorRunStats().stream().noneMatch(s -> s.failed()));
                                return r;
                            });
            var witnesses =
                    result.sensitiveDataFound().stream()
                            .filter(d -> witness.equals(d.value()) && "AVS_NUMBER".equals(d.type()))
                            .map(d -> d.startingPosition())
                            .sorted()
                            .toList();
            assertEquals(List.copyOf(starts), witnesses);
            System.out.printf(
                    "Verified %d UTF-16 units, %d calls, %d AVS witnesses.%n",
                    length, calls.get(), witnesses.size());
        } finally {
            channel.shutdownNow();
            meters.close();
        }
    }
}
