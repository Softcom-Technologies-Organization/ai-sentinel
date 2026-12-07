
package pro.softcom.aisentinel.infrastructure.pii.reporting.adapter.out;

import lombok.extern.slf4j.Slf4j;
import org.springframework.stereotype.Component;
import org.springframework.transaction.annotation.Transactional;
import pro.softcom.aisentinel.application.pii.scan.port.out.ScanCheckpointRepository;
import pro.softcom.aisentinel.domain.pii.ScanStatus;
import pro.softcom.aisentinel.domain.pii.reporting.ScanCheckpoint;
import pro.softcom.aisentinel.infrastructure.pii.reporting.adapter.out.jpa.DetectionCheckpointRepository;
import pro.softcom.aisentinel.infrastructure.pii.reporting.adapter.out.jpa.entity.ScanCheckpointEntity;

import java.time.LocalDateTime;
import java.time.ZoneId;
import java.util.List;
import java.util.Optional;

/**
 * PostgreSQL-backed implementation of ScanCheckpointRepository. Business intent: persist
 * fine-grained resume positions (page/attachment) per scan & space. Now implemented with Spring
 * Data JPA/Hibernate for simplicity and maintainability.
 */
@Component
@Slf4j
public class ScanCheckpointPersistenceAdapter implements ScanCheckpointRepository {

    private final DetectionCheckpointRepository jpaRepository;

    public ScanCheckpointPersistenceAdapter(DetectionCheckpointRepository jpaRepository) {
        this.jpaRepository = jpaRepository;
    }

    @Override
    @Transactional
    public void save(ScanCheckpoint checkpoint) {
        if (checkpoint == null || isBlank(checkpoint.scanId()) || isBlank(checkpoint.spaceKey())) {
            return;
        }

        LocalDateTime lastUpdated =
            checkpoint.updatedAt() == null ? LocalDateTime.now(ZoneId.systemDefault()) : checkpoint.updatedAt();

        // Use PostgreSQL UPSERT (INSERT ... ON CONFLICT DO UPDATE) for atomic operation
        jpaRepository.upsertCheckpoint(
            checkpoint.scanId(),
            checkpoint.spaceKey(),
            checkpoint.lastProcessedPageId(),
            checkpoint.lastProcessedAttachmentName(),
            checkpoint.scanStatus().name(),
            checkpoint.progressPercentage(),
            lastUpdated
        );
    }

    @Override
    public boolean hasCompletedPage(String scanId, String spaceKey, String pageId) {
        return jpaRepository.hasCompletedPage(scanId, spaceKey, pageId);
    }

    @Override
    public Optional<ScanCheckpoint> findByScanAndSpace(String scanId, String spaceKey) {
        if (isBlank(scanId) || isBlank(spaceKey)) {
            return Optional.empty();
        }
        return jpaRepository.findByScanIdAndSpaceKey(scanId, spaceKey)
            .map(ScanCheckpointPersistenceAdapter::toDomain);
    }

    @Override
    public List<ScanCheckpoint> findByScan(String scanId) {
        if (isBlank(scanId)) {
            return List.of();
        }
        return jpaRepository.findByScanIdOrderBySpaceKey(scanId).stream()
            .map(ScanCheckpointPersistenceAdapter::toDomain).toList();
    }

    @Override
    public List<ScanCheckpoint> findBySpace(String spaceKey) {
        if (isBlank(spaceKey)) {
            return List.of();
        }
        return jpaRepository.findBySpaceKeyOrderByUpdatedAtDesc(spaceKey).stream()
            .map(ScanCheckpointPersistenceAdapter::toDomain).toList();
    }

    @Override
    public Optional<ScanCheckpoint> findLatestBySpace(String spaceKey) {
        if (isBlank(spaceKey)) {
            return Optional.empty();
        }
        return jpaRepository.findFirstBySpaceKeyOrderByUpdatedAtDesc(spaceKey)
            .map(ScanCheckpointPersistenceAdapter::toDomain);
    }

    @Override
    public List<ScanCheckpoint> findAllLatestCheckpoints() {
        return jpaRepository.findAllLatestCheckpoints().stream()
            .map(ScanCheckpointPersistenceAdapter::toDomain)
            .toList();
    }

    @Override
    public void deleteByScan(String scanId) {
        if (isBlank(scanId)) {
            return;
        }
        jpaRepository.deleteByScanId(scanId);
    }

    @Override
    @Transactional
    public void deleteActiveScanCheckpoints() {
        log.info("[PURGE] Deleting all active scan checkpoints (RUNNING/PAUSED status)");
        jpaRepository.deleteActiveScanCheckpoints();
        log.info("[PURGE] Active scan checkpoints deleted successfully");
    }

    @Override
    @Transactional
    public void deleteAllCheckpointsForSpaces(List<String> spaceKeys) {
        if (spaceKeys == null || spaceKeys.isEmpty()) {
            return;
        }
        log.info("[PURGE] Deleting ALL scan checkpoints for {} spaces", spaceKeys.size());
        jpaRepository.deleteAllCheckpointsForSpaces(spaceKeys);
        log.info("[PURGE] All scan checkpoints for spaces deleted successfully");
    }

    @Override
    @Transactional
    public int pauseUnfinishedCheckpoints(String scanId) {
        if (isBlank(scanId)) {
            return 0;
        }
        return jpaRepository.pauseUnfinishedCheckpoints(scanId);
    }

    @Override
    @Transactional
    public int resumeAllPausedCheckpoints(String scanId) {
        if (isBlank(scanId)) {
            return 0;
        }
        return jpaRepository.resumeAllPausedCheckpoints(scanId);
    }

    /**
     * Marks stale RUNNING/PAUSED checkpoints outside the given scope as INTERRUPTED.
     * Interrupted work is marked INTERRUPTED, never COMPLETED, so partial scans are never
     * presented as fully scanned (which would hide the PII on their unscanned pages).
     */
    @Override
    @Transactional
    public int resolveStaleActiveCheckpoints(List<String> spaceKeys) {
        if (spaceKeys == null || spaceKeys.isEmpty()) {
            return 0;
        }
        return jpaRepository.resolveStaleActiveCheckpoints(spaceKeys);
    }

    public static ScanCheckpoint toDomain(ScanCheckpointEntity e) {
        return ScanCheckpoint.builder()
            .scanId(e.getScanId())
            .spaceKey(e.getSpaceKey())
            .lastProcessedPageId(e.getLastProcessedPageId())
            .lastProcessedAttachmentName(e.getLastProcessedAttachmentName())
            .scanStatus(parseStatus(e.getStatus()))
            .progressPercentage(e.getProgressPercentage())
            .updatedAt(e.getUpdatedAt())
            .build();
    }

    private static ScanStatus parseStatus(String s) {
        return ScanStatus.valueOf(s);
    }

    private static boolean isBlank(String s) {
        return s == null || s.isBlank();
    }
}