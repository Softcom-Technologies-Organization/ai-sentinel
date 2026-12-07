package pro.softcom.aisentinel.application.pii.reporting.service;

import lombok.RequiredArgsConstructor;
import lombok.extern.slf4j.Slf4j;
import pro.softcom.aisentinel.application.pii.remediation.port.out.FindingRemediationStore;
import pro.softcom.aisentinel.application.pii.remediation.service.ScanEventFindingResolver;
import pro.softcom.aisentinel.application.pii.reporting.SeverityCalculationService;
import pro.softcom.aisentinel.application.pii.reporting.port.out.ScanResultQuery;
import pro.softcom.aisentinel.domain.pii.remediation.FindingRemediation;
import pro.softcom.aisentinel.domain.pii.remediation.FindingRemediationStatus;
import pro.softcom.aisentinel.domain.pii.reporting.ConfluenceContentScanResult;
import pro.softcom.aisentinel.domain.pii.reporting.DetectedPersonallyIdentifiableInformation;
import pro.softcom.aisentinel.domain.pii.reporting.PersonallyIdentifiableInformationSeverity;
import pro.softcom.aisentinel.domain.pii.reporting.SeverityCounts;
import pro.softcom.aisentinel.domain.pii.scan.ContentPiiDetection.DetectorSource;

import java.util.ArrayList;
import java.util.EnumMap;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.stream.Collectors;

/**
 * Read-time exclusion of findings flagged {@code FALSE_POSITIVE} from the reporting read paths
 * (Confluence dashboard and Excel detection report).
 *
 * <p>Those read paths are unaware of the remediation lifecycle: a finding reported as a false
 * positive in the obfuscation review must nevertheless disappear from the dashboard — both from
 * the per-item PII detail and from the severity counters — and from a regenerated detection
 * report. This service joins the reporting scan events with the remediation projection at read
 * time, using the same stable {@code findingId} identity as the remediation context, and:
 * <ul>
 *   <li>{@link #excludeFalsePositives} strips false-positive detections from each item, recomputes
 *       the per-item severity/type summaries and drops items left with no detection;</li>
 *   <li>{@link #correctCounts} subtracts occurrences from the severity and type counters
 *       before the dashboard calculates totals, filters, sorting and facets.</li>
 * </ul>
 *
 * <p>Summary reads load scan events only for spaces with confirmed false positives or
 * incomplete type aggregates.</p>
 *
 * <p>The join is fail-open: if the remediation projection cannot be read, the affected space is left
 * unfiltered (and its counters undecremented) rather than hiding genuine PII.</p>
 */
@RequiredArgsConstructor
@Slf4j
public class FalsePositiveDetectionFilter {

    private static final Set<FindingRemediationStatus> FALSE_POSITIVE_ONLY =
            Set.of(FindingRemediationStatus.FALSE_POSITIVE);

    private final FindingRemediationStore findingRemediationStore;
    private final ScanEventFindingResolver findingResolver;
    private final SeverityCalculationService severityCalculationService;
    private final ScanResultQuery scanResultQuery;

    /**
     * Returns the given items with false-positive detections removed. Items belonging to a space
     * without any false-positive row are returned unchanged; items left with no detection are
     * dropped entirely.
     */
    public List<ConfluenceContentScanResult> excludeFalsePositives(List<ConfluenceContentScanResult> items) {
        if (items == null || items.isEmpty()) {
            return items == null ? List.of() : items;
        }
        Map<String, Set<String>> falsePositiveIdsBySpace = new HashMap<>();
        List<ConfluenceContentScanResult> result = new ArrayList<>(items.size());
        for (ConfluenceContentScanResult item : items) {
            Set<String> falsePositiveIds =
                    falsePositiveIdsBySpace.computeIfAbsent(item.spaceKey(), this::falsePositiveIds);
            ConfluenceContentScanResult filtered = excludeFrom(item, falsePositiveIds);
            if (filtered != null) {
                result.add(filtered);
            }
        }
        return result;
    }

    /**
     * Net counts for a scan and space. Older scans can have missing type aggregates, so use
     * their stored detections to fill that breakdown. Keep the original severity buckets:
     * a type may have been reclassified after the scan was recorded.
     */
    public DetectionCounts correctCounts(String scanId, String spaceKey,
                                         SeverityCounts severity, Map<String, Integer> types) {
        DetectionCounts original = new DetectionCounts(severity, types);
        if (scanId == null || spaceKey == null || (severity.total() == 0 && types.isEmpty())) {
            return original;
        }

        boolean rebuildTypes = severity.total() != types.values().stream().mapToInt(Integer::intValue).sum();
        Map<String, PersonallyIdentifiableInformationSeverity> severityByFindingId = new HashMap<>();
        for (FindingRemediation row : falsePositiveRows(spaceKey)) {
            severityByFindingId.putIfAbsent(row.findingId(), row.severity());
        }
        if (!rebuildTypes && severityByFindingId.isEmpty()) {
            return original;
        }

        try {
            var removedBySeverity = new EnumMap<PersonallyIdentifiableInformationSeverity, Integer>(
                    PersonallyIdentifiableInformationSeverity.class);
            Map<String, Integer> netTypes = new HashMap<>();
            Set<String> falsePositiveIds = severityByFindingId.keySet();
            for (ConfluenceContentScanResult event :
                    scanResultQuery.listItemEventsEncryptedByScanIdAndSpaceKey(scanId, spaceKey)) {
                for (DetectedPersonallyIdentifiableInformation detection : detectionsOf(event)) {
                    String id = falsePositiveIds.isEmpty() ? null : findingResolver.stableFindingId(event, detection);
                    String type = detection.piiType();
                    if (id != null && falsePositiveIds.contains(id)) {
                        removedBySeverity.merge(severityByFindingId.get(id), 1, Integer::sum);
                    } else if (type != null) {
                        netTypes.merge(type, 1, Integer::sum);
                    }
                }
            }
            SeverityCounts netSeverity = new SeverityCounts(
                    Math.max(0, severity.high() - removedBySeverity.getOrDefault(
                            PersonallyIdentifiableInformationSeverity.HIGH, 0)),
                    Math.max(0, severity.medium() - removedBySeverity.getOrDefault(
                            PersonallyIdentifiableInformationSeverity.MEDIUM, 0)),
                    Math.max(0, severity.low() - removedBySeverity.getOrDefault(
                            PersonallyIdentifiableInformationSeverity.LOW, 0)));
            return new DetectionCounts(netSeverity, Map.copyOf(netTypes));
        } catch (Exception failure) {
            log.warn("[FP_FILTER] Could not correct detection counts for space {}: {}", spaceKey, failure.getMessage());
            return original;
        }
    }

    public record DetectionCounts(SeverityCounts severity, Map<String, Integer> types) {}

    /**
     * Counts final detections attributed to each detector, using the same exclusion as the item list.
     */
    public Map<String, Integer> retainedDetectionsByDetector(String scanId, String spaceKey) {
        List<ConfluenceContentScanResult> items =
                scanResultQuery.listItemEventsEncryptedByScanIdAndSpaceKey(scanId, spaceKey);
        return excludeFalsePositives(items).stream()
                .flatMap(item -> detectionsOf(item).stream())
                .collect(Collectors.groupingBy(
                        hit -> (hit.source() == null ? DetectorSource.UNKNOWN_SOURCE : hit.source()).name(),
                        Collectors.summingInt(hit -> 1)));
    }

    private List<FindingRemediation> falsePositiveRows(String spaceKey) {
        try {
            return findingRemediationStore.findBySpace(spaceKey, FALSE_POSITIVE_ONLY);
        } catch (Exception failure) {
            log.warn("[FP_FILTER] Could not load false-positive findings for space {}: {} "
                    + "— leaving it unfiltered", spaceKey, failure.getMessage());
            return List.of();
        }
    }

    private Set<String> falsePositiveIds(String spaceKey) {
        return falsePositiveRows(spaceKey).stream()
                .map(FindingRemediation::findingId)
                .collect(Collectors.toSet());
    }

    private ConfluenceContentScanResult excludeFrom(ConfluenceContentScanResult item,
                                                    Set<String> falsePositiveIds) {
        if (falsePositiveIds.isEmpty()) {
            return item;
        }
        List<DetectedPersonallyIdentifiableInformation> detections = detectionsOf(item);
        List<DetectedPersonallyIdentifiableInformation> kept = detections.stream()
                .filter(detection -> !isFalsePositive(item, detection, falsePositiveIds))
                .toList();
        if (kept.size() == detections.size()) {
            return item;
        }
        if (kept.isEmpty()) {
            return null;
        }
        return item.toBuilder()
                .detectedPIIs(kept)
                .detectedPiiCountBySeverity(severitySummary(kept))
                .detectedPiiCountByType(typeSummary(kept))
                .severity(highestSeverity(kept))
                .build();
    }

    private boolean isFalsePositive(ConfluenceContentScanResult event,
                                    DetectedPersonallyIdentifiableInformation detection,
                                    Set<String> falsePositiveIds) {
        String findingId = findingResolver.stableFindingId(event, detection);
        return findingId != null && falsePositiveIds.contains(findingId);
    }

    private static List<DetectedPersonallyIdentifiableInformation> detectionsOf(ConfluenceContentScanResult event) {
        return event.detectedPIIs() == null ? List.of() : event.detectedPIIs();
    }

    private Map<String, Integer> severitySummary(List<DetectedPersonallyIdentifiableInformation> detections) {
        SeverityCounts counts = severityCalculationService.aggregateCounts(detections);
        return Map.of("high", counts.high(), "medium", counts.medium(), "low", counts.low());
    }

    private static Map<String, Integer> typeSummary(List<DetectedPersonallyIdentifiableInformation> detections) {
        return detections.stream()
                .filter(detection -> detection.piiType() != null)
                .collect(Collectors.groupingBy(
                        DetectedPersonallyIdentifiableInformation::piiType,
                        Collectors.summingInt(detection -> 1)));
    }

    private PersonallyIdentifiableInformationSeverity highestSeverity(
            List<DetectedPersonallyIdentifiableInformation> detections) {
        PersonallyIdentifiableInformationSeverity highest = null;
        for (DetectedPersonallyIdentifiableInformation detection : detections) {
            PersonallyIdentifiableInformationSeverity severity =
                    severityCalculationService.calculateSeverity(detection.piiType());
            if (highest == null || severity.compareTo(highest) < 0) {
                highest = severity;
            }
        }
        return highest;
    }
}
