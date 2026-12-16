package pro.softcom.aisentinel.infrastructure.pii.detection.adapter.out.entity;

import org.junit.jupiter.api.Test;

import java.time.LocalDateTime;
import java.time.ZoneId;

import static org.assertj.core.api.Assertions.assertThat;

class PiiTypeConfigEntityTest {

    @Test
    void Should_UseOneTimestamp_When_CreatingConfig() {
        var entity = new PiiTypeConfigEntity();
        entity.onCreate();

        assertThat(entity.getCreatedAt()).isNotNull().isEqualTo(entity.getUpdatedAt());
        assertThat(entity.getUpdatedBy()).isEqualTo("system");
    }

    @Test
    void Should_OnlyRefreshUpdatedAt_When_UpdatingConfig() {
        var entity = new PiiTypeConfigEntity();
        entity.setCreatedAt(LocalDateTime.MIN);
        entity.setUpdatedBy("operator");
        var before = LocalDateTime.now(ZoneId.systemDefault());

        entity.onUpdate();

        assertThat(entity.getUpdatedAt()).isBetween(before, LocalDateTime.now(ZoneId.systemDefault()));
        assertThat(entity.getCreatedAt()).isEqualTo(LocalDateTime.MIN);
        assertThat(entity.getUpdatedBy()).isEqualTo("operator");
    }
}
