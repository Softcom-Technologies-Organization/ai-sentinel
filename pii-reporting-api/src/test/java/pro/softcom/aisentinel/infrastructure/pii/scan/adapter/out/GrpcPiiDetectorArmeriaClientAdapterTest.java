package pro.softcom.aisentinel.infrastructure.pii.scan.adapter.out;

import org.junit.jupiter.api.Test;
import pii_detection.PIIDetectionServiceGrpc.PIIDetectionServiceBlockingStub;
import pii_detection.PiiDetection.PIIDetectionResponse;
import pro.softcom.aisentinel.infrastructure.pii.scan.adapter.out.config.PiiDetectorConfig;

import java.time.LocalDateTime;
import java.time.ZoneId;
import java.util.concurrent.TimeUnit;

import static org.assertj.core.api.Assertions.assertThat;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.when;

class GrpcPiiDetectorArmeriaClientAdapterTest {

    @Test
    void Should_RecordLocalAnalysisTime_When_NoDetectionsAreReturned() {
        var config = new PiiDetectorConfig("localhost", 50051, 0.42f, 1500L, 2000L);
        var stub = mock(PIIDetectionServiceBlockingStub.class);
        when(stub.withDeadlineAfter(config.requestTimeoutMs(), TimeUnit.MILLISECONDS)).thenReturn(stub);
        when(stub.detectPII(any())).thenReturn(PIIDetectionResponse.getDefaultInstance());
        var adapter = new GrpcPiiDetectorArmeriaClientAdapter(config, stub);
        var zone = ZoneId.systemDefault();
        var before = LocalDateTime.now(zone);

        var result = adapter.analyzeContent("example");

        assertThat(result.analysisDate()).isBetween(before, LocalDateTime.now(zone));
    }
}
