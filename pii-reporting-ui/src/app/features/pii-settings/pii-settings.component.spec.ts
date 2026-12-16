import { ComponentFixture, TestBed } from '@angular/core/testing';
import { provideRouter, Router } from '@angular/router';
import { TranslocoTestingModule } from '@jsverse/transloco';
import { of } from 'rxjs';
import { PiiTypeConfig } from '../../core/models/pii-detection-config.model';
import { PiiDetectionConfigService } from '../../core/services/pii-detection-config.service';
import { PiiSettingsComponent } from './pii-settings.component';

describe('PiiSettingsComponent', () => {
  const type: PiiTypeConfig = {
    id: 1, detector: 'GLINER', category: 'contact', piiType: 'EMAIL', enabled: false, threshold: 0.8
  };
  const label = 'A.b <em>axb</em> a.B';
  const service = {
    getConfig: () => of({
      glinerEnabled: true, presidioEnabled: false, regexEnabled: false, defaultThreshold: 0.8, nbOfLabelByPass: 35
    }),
    getPiiTypesGroupedForUI: () => of(['PRESIDIO', 'GLINER'].map(detector => ({
      detector, categories: [{ category: type.category, types: [{ ...type, detector }] }]
    }))),
    updateConfig: jest.fn(),
    bulkUpdatePiiTypeConfigs: jest.fn()
  };
  let fixture: ComponentFixture<PiiSettingsComponent>;
  let component: PiiSettingsComponent;

  beforeEach(() => {
    jest.clearAllMocks();
    TestBed.configureTestingModule({
      imports: [
        PiiSettingsComponent,
        TranslocoTestingModule.forRoot({
          langs: { en: { settings: { piiTypes: {
            typeNames: { EMAIL: label },
            detectors: { gliner: 'GLiNER', presidio: 'Presidio' }
          } } } },
          translocoConfig: { availableLangs: ['en'], defaultLang: 'en' },
          preloadLangs: true
        })
      ],
      providers: [provideRouter([]), { provide: PiiDetectionConfigService, useValue: service }]
    });
    fixture = TestBed.createComponent(PiiSettingsComponent);
    component = fixture.componentInstance;
  });

  it('Should_DisplayIndependentAccordionsInOrder_When_PresidioIsReturnedFirst', async () => {
    fixture.detectChanges();
    await fixture.whenStable();

    const root: HTMLElement = fixture.nativeElement;
    const sections = root.querySelectorAll('.detector-section');
    expect(sections[0].querySelector('.gliner-badge')?.textContent?.trim()).toBe('GLiNER');
    expect(sections[1].querySelector('.presidio-badge')?.textContent?.trim()).toBe('Presidio');

    const headers = root.querySelectorAll<HTMLElement>('p-accordion-header');
    headers[0].click();
    fixture.detectChanges();
    expect(headers[0].getAttribute('aria-expanded')).toBe('true');
    expect(headers[1].getAttribute('aria-expanded')).toBe('false');
  });

  it('Should_HighlightOnlyLiteralMatches_When_TheLabelContainsMarkup', async () => {
    fixture.detectChanges();
    await fixture.whenStable();
    component.onSearchChange('a.b');
    fixture.detectChanges();

    const root: HTMLElement = fixture.nativeElement;
    expect(root.querySelectorAll('p-accordion-header[aria-expanded="true"]')).toHaveLength(2);
    const name = root.querySelector<HTMLElement>('.type-name')!;
    expect(name.textContent).toBe(label);
    expect(name.querySelector('em')).toBeNull();
    expect(Array.from(name.querySelectorAll('mark'), mark => mark.textContent)).toEqual(['A.b', 'a.B']);
  });

  it('Should_NavigateHome_When_CancellingStandaloneSettings', () => {
    const navigate = jest.spyOn(TestBed.inject(Router), 'navigate').mockResolvedValue(true);

    component.onCancel();

    expect(navigate).toHaveBeenCalledWith(['/']);
  });

  it('Should_SkipSaving_When_OnlyTheInvalidDetectorFormChanged', () => {
    component.configForm.markAsDirty();
    component.configForm.patchValue({ defaultThreshold: 2 });

    component.onSaveAll();

    expect(service.updateConfig).not.toHaveBeenCalled();
    expect(service.bulkUpdatePiiTypeConfigs).not.toHaveBeenCalled();
    expect(component.saving()).toBe(false);
  });

  it.each([
    { detectorChanged: true, typeChanged: false },
    { detectorChanged: false, typeChanged: true },
    { detectorChanged: true, typeChanged: true }
  ])(
    'Should_SaveOnlyChanges_When_DetectorChanged=$detectorChanged And TypeChanged=$typeChanged',
    ({ detectorChanged, typeChanged }) => {
      const config = component.configForm.value;
      service.updateConfig.mockReturnValue(of(config));
      service.bulkUpdatePiiTypeConfigs.mockReturnValue(of([type]));
      if (detectorChanged) component.configForm.markAsDirty();
      if (typeChanged) component.modifiedPiiTypes.set(new Map([['GLINER:EMAIL', type]]));

      component.onSaveAll();

      expect(service.updateConfig).toHaveBeenCalledTimes(Number(detectorChanged));
      expect(service.bulkUpdatePiiTypeConfigs).toHaveBeenCalledTimes(Number(typeChanged));
      expect(component.currentConfig()).toEqual(detectorChanged ? config : null);
      expect(component.originalPiiTypes().get('GLINER:EMAIL')).toEqual(typeChanged ? type : undefined);
      expect(component.hasUnsavedChanges).toBe(false);
      expect(component.saving()).toBe(false);
    }
  );
});
