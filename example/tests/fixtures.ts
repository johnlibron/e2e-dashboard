import { test as base } from '@playwright/test';
import { withCapture } from '../../src/capture';

export const test = withCapture(base);
export { expect } from '@playwright/test';
