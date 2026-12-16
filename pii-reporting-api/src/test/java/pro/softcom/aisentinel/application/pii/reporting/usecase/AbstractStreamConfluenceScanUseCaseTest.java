package pro.softcom.aisentinel.application.pii.reporting.usecase;

import io.grpc.Status;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.CsvSource;
import pro.softcom.aisentinel.application.confluence.service.ConfluenceAccessor;
import pro.softcom.aisentinel.application.pii.reporting.service.AttachmentProcessor;
import pro.softcom.aisentinel.application.pii.reporting.service.AttachmentTextExtracted;
import pro.softcom.aisentinel.application.pii.reporting.service.ContentScanOrchestrator;
import pro.softcom.aisentinel.application.pii.reporting.service.parser.HtmlContentParser;
import pro.softcom.aisentinel.application.pii.scan.port.out.PiiDetectorClient;
import pro.softcom.aisentinel.domain.confluence.AttachmentInfo;
import pro.softcom.aisentinel.domain.confluence.ConfluencePage;
import reactor.core.publisher.Flux;

import java.time.Duration;
import java.util.List;
import java.util.concurrent.CompletableFuture;

import static org.mockito.Mockito.RETURNS_MOCKS;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

class AbstractStreamConfluenceScanUseCaseTest {

    @ParameterizedTest
    @CsvSource({
        "DEADLINE_EXCEEDED, PII detection timeout (gRPC DEADLINE_EXCEEDED) for page: Example",
        "UNAVAILABLE, PII detection failed (gRPC UNAVAILABLE)"
    })
    void Should_ReportAttachmentAndPageErrors_When_GrpcFails(Status.Code code, String expectedPageError) {
        var page = ConfluencePage.builder().id("1").title("Example").spaceKey("S")
            .content(new ConfluencePage.HtmlContent("content")).build();
        var file = new AttachmentInfo("file.pdf", "pdf", "application/pdf", "https://example.org/file.pdf");
        var events = mock(ContentScanOrchestrator.class, RETURNS_MOCKS);
        var scan = new AbstractStreamConfluenceScanUseCase(mock(ConfluenceAccessor.class), mock(PiiDetectorClient.class),
            events, mock(AttachmentProcessor.class), () -> Duration.ofSeconds(5), new HtmlContentParser()) {};
        when(scan.confluenceAccessor.getPageAttachments("1")).thenReturn(CompletableFuture.completedFuture(List.of(file)));
        when(scan.attachmentProcessor.extractAttachmentsText("1", List.of(file)))
            .thenReturn(Flux.just(new AttachmentTextExtracted(file, "attachment")));
        when(scan.piiDetectorClient.analyzeContent("attachment")).thenThrow(Status.DEADLINE_EXCEEDED.asRuntimeException());
        when(scan.piiDetectorClient.analyzeContent("content")).thenThrow(Status.fromCode(code).asRuntimeException());
        when(events.calculateProgress(1, 1)).thenReturn(100.0);

        scan.runScanFlux("scan", "S", List.of(page), 0, 1).blockLast(Duration.ofSeconds(5));

        verify(events).createErrorEvent("scan", "S", "1",
            "PII detection timeout (gRPC DEADLINE_EXCEEDED) for attachment: file.pdf", 100.0);
        verify(events).createErrorEvent("scan", "S", "1", expectedPageError, 100.0);
    }
}
